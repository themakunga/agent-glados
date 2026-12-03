#!/usr/bin/env python3
"""Validated GLaDOS catalog, request hooks and completion playback."""

import argparse
import fcntl
import hashlib
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator, FormatChecker, ValidationError

SKILL = Path(__file__).resolve().parents[1]
AGENTS = ("codex", "claude-code", "hermes", "gemini", "openclaw", "zeroclaw", "opencode")
INPUT_TOOLS = r"(^|[._])(?:request_user_input|question)(?:_async)?$"
ALERT_EVENTS = ("permission", "input", "start", "failure")


class UniqueLoader(yaml.SafeLoader):
    """Reject duplicate YAML keys rather than silently discarding configuration."""


def mapping(loader, node):
    result = {}
    for key, value in node.value:
        key = loader.construct_object(key)
        if key in result:
            raise ValueError("Duplicate YAML key")
        result[key] = loader.construct_object(value)
    return result


UniqueLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)


def read(path):
    return yaml.load(Path(path).read_text(), Loader=UniqueLoader)


def validate(kind, value):
    schema = json.loads((SKILL / "schemas" / f"{kind}.json").read_text())
    checker = FormatChecker()

    @checker.checks("date-time", raises=(ValueError, TypeError))
    def timestamp(text):
        return (
            isinstance(text, str)
            and re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", text
            )
            is not None
            and datetime.fromisoformat(text).tzinfo is not None
        )

    @checker.checks("date", raises=(ValueError, TypeError))
    def day(text):
        return isinstance(text, str) and date.fromisoformat(text).isoformat() == text

    Draft202012Validator(schema, format_checker=checker).validate(value)
    return value


def config_at(vault):
    vault = Path(vault).expanduser().resolve(strict=True)
    if not vault.is_relative_to((Path.home() / ".vaults").resolve()):
        raise ValueError("The amgmt directory must be beneath ~/.vaults")
    return vault, validate_config(read(vault / ".glados.config.yaml"))


def validate_config(config):
    validate("config", config)
    if any(not Path(p["path"]).expanduser().is_absolute() for p in config["projects"]):
        raise ValueError("Project paths must be absolute or home-relative")
    names = [p["name"] for p in config["projects"]]
    if len(names) != len(set(names)):
        raise ValueError("Project names must be unique")
    if set(config["tts"]["hooks"]) - set(names):
        raise ValueError("Unknown project in event settings")
    return config


def catalog_at(vault, config):
    path = vault / ".glados/phrases.yaml"
    data = validate("phrases", read(path)) if path.exists() else {"phrases": [], "renewed": {}}
    names = {p["name"] for p in config["projects"]}
    ids = [p["id"] for p in data["phrases"]]
    if len(ids) != len(set(ids)) or set(data["renewed"]) - names:
        raise ValueError("Duplicate phrase IDs or unknown renewal project")
    for phrase in data["phrases"]:
        if phrase["project"] not in names or len(phrase["phrase"]) > config["tts"]["max_length"]:
            raise ValueError("Unknown phrase project or excessive length")
        if phrase["phrase"] != " ".join(phrase["phrase"].split()):
            raise ValueError("Phrases must be single normalized lines")
        if next(p for p in config["projects"] if p["name"] == phrase["project"])["private"]:
            raise ValueError("Private projects cannot have synchronized phrases")
    return data


def alerts_at(vault):
    path = vault / ".glados/alerts.yaml"
    return validate(
        "alerts", read(path if path.exists() else SKILL / "templates/alerts.example.yaml")
    )


def renew_alerts(vault, proposals):
    vault, config = config_at(vault)
    validate("alerts", proposals)
    if any(len(text) > config["tts"]["max_length"] for pool in proposals.values() for text in pool):
        raise ValueError("Alert exceeds configured length")
    with lock(state_dir(vault) / "alerts.lock"):
        atomic(vault / ".glados/alerts.yaml", yaml.safe_dump(proposals, sort_keys=False))


def atomic(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def state_dir(vault):
    key = hashlib.sha256(str(Path(vault).expanduser().resolve()).encode()).hexdigest()[:16]
    return Path.home() / ".local/state/glados" / key


def voice(vault, action):
    marker = state_dir(vault) / "voice-paused"
    with lock(marker.with_suffix(".lock")):
        if action == "pause":
            atomic(marker, "paused\n")
        elif action == "resume":
            marker.unlink(missing_ok=True)
        return "paused" if marker.exists() else "unpaused"


@contextmanager
def lock(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def projects(config, agent):
    if not config["enable"] or not config["agents"].get(agent, {}).get("enable", False):
        return []
    available = []
    for project in config["projects"]:
        root = Path(project["path"]).expanduser().resolve()
        if project["enable"] and not project["private"] and root.is_dir():
            available.append((project, root))
    return available


def due(vault, config, agent):
    alerts_at(vault)
    data = catalog_at(vault, config)
    return [
        p["name"]
        for p, _ in projects(config, agent)
        if data["renewed"].get(p["name"]) != date.today().isoformat()
    ]


def renew(vault, agent, name, proposals, *, force=False):
    with lock(state_dir(vault) / "catalog.lock"):
        vault, config = config_at(vault)
        if name not in [p["name"] for p, _ in projects(config, agent)]:
            raise ValueError("Project is disabled, private or unavailable")
        data = catalog_at(vault, config)
        today = date.today()
        if data["renewed"].get(name) == today.isoformat() and not force:
            return False
        if not isinstance(proposals, list) or len(proposals) not in (0, 2):
            raise ValueError(
                "Supply two phrases, or an empty list after inspecting an empty project"
            )
        texts = []
        for item in proposals:
            if not isinstance(item, dict) or set(item) != {"phrase", "topic"}:
                raise ValueError("Each proposal requires only phrase and topic")
            texts.append(item["phrase"])
        if any(not isinstance(t, str) for t in texts) or len(set(texts)) != len(texts):
            raise ValueError("Phrases must be distinct strings")
        if set(texts) & {p["phrase"] for p in data["phrases"]}:
            raise ValueError("Phrase text already exists")
        cutoff = today - timedelta(days=7)
        data["phrases"] = [
            p
            for p in data["phrases"]
            if p["project"] != name
            or datetime.fromisoformat(p["created_at"]).astimezone().date() > cutoff
        ]
        topics = {p["topic"] for p in proposals}
        for record in data["phrases"]:
            if record["project"] == name and record["topic"] not in topics:
                record["enable"] = False
                record["updated_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        now = datetime.now(UTC).isoformat(timespec="seconds")
        for slot, item in enumerate(proposals):
            identifier = hashlib.sha256(f"{name}:{today}:{slot}".encode()).hexdigest()
            data["phrases"] = [p for p in data["phrases"] if p["id"] != identifier]
            data["phrases"].append(
                dict(
                    item,
                    id=identifier,
                    project=name,
                    event="completion",
                    enable=True,
                    created_at=now,
                    updated_at=now,
                )
            )
        data["renewed"][name] = today.isoformat()
        validate("phrases", data)
        # Reuse the complete cross-file validation before replacing the catalog.
        for record in data["phrases"]:
            if len(record["phrase"]) > config["tts"]["max_length"] or record["phrase"] != " ".join(
                record["phrase"].split()
            ):
                raise ValueError("Phrase exceeds configured length or contains extra whitespace")
        atomic(vault / ".glados/phrases.yaml", yaml.safe_dump(data, sort_keys=False))
        return True


def speak(vault, config, agent, cwd, session, *, event="completion"):
    if (
        not session
        or not cwd
        or not config["tts"]["enable"]
        or not config["agents"].get(agent, {}).get("tts_enable", False)
        or (state_dir(vault) / "voice-paused").exists()
    ):
        return False
    cwd = Path(cwd).resolve(strict=True)
    containing = [
        p for p in config["projects"] if cwd.is_relative_to(Path(p["path"]).expanduser().resolve())
    ]
    if any(not p["enable"] or p["private"] for p in containing):
        return False
    matches = [(p, root) for p, root in projects(config, agent) if cwd.is_relative_to(root)]
    if not matches:
        return False
    project, _ = max(matches, key=lambda pair: len(pair[1].parts))
    if not config["tts"]["hooks"].get(project["name"], {}).get(event, False):
        return False
    if event in ALERT_EVENTS:
        pool = [
            text
            for text in alerts_at(vault).get(event, [])
            if len(text) <= config["tts"]["max_length"]
        ]
        if not pool:
            return False
        executable = shutil.which("glados-say")
        if not executable:
            raise ValueError("glados-say is unavailable; declare it through Nix")
        key = hashlib.sha256(f"{agent}:{project['name']}:{event}".encode()).hexdigest()
        previous_path = state_dir(vault) / f"last-alert-{key}.txt"
        marker = previous_path.with_suffix(".json")
        with lock(previous_path.with_suffix(".lock")):
            if voice(vault, "status") == "paused":
                return False
            if (
                event == "permission"
                and marker.exists()
                and time.time() - json.loads(marker.read_text()) < 30
            ):
                return False
            previous = previous_path.read_text() if previous_path.exists() else None
            phrase = random.choice([text for text in pool if text != previous] or pool)
            subprocess.run([executable, phrase], check=True, timeout=300)
            atomic(previous_path, phrase)
            if event == "permission":
                atomic(marker, json.dumps(time.time()))
        return True
    pool = [
        p["phrase"]
        for p in catalog_at(vault, config)["phrases"]
        if p["enable"]
        and p["event"] == "completion"
        and p["project"] == project["name"]
        and datetime.fromisoformat(p["created_at"]).astimezone().date()
        > date.today() - timedelta(days=7)
    ]
    if not pool:
        return False
    key = hashlib.sha256(f"{agent}:{session}".encode()).hexdigest()
    marker = state_dir(vault) / f"spoken-{key}.json"
    scope_key = hashlib.sha256(f"{agent}:{project['name']}".encode()).hexdigest()
    last_phrase = state_dir(vault) / f"last-phrase-{scope_key}.txt"
    with lock(marker.with_suffix(".lock")), lock(last_phrase.with_suffix(".lock")):
        if voice(vault, "status") == "paused":
            return False
        now = time.time()
        if marker.exists() and now - json.loads(marker.read_text()) < 30:
            return False
        executable = shutil.which("glados-say")
        if not executable:
            raise ValueError("glados-say is unavailable; declare it through Nix")
        previous = last_phrase.read_text() if last_phrase.exists() else None
        phrase = random.choice([text for text in pool if text != previous] or pool)
        subprocess.run([executable, phrase], check=True, timeout=300)
        atomic(last_phrase, phrase)
        atomic(marker, json.dumps(time.time()))
    return True


def request(vault, config, agent):
    names = due(vault, config, agent)
    if not names:
        return ""
    return (
        f"Use the GLaDOS skill at {SKILL}. Renew these projects before completing this request: "
        + json.dumps(names)
        + ". Inspect authorized non-private context; write two short, dryly "
        "sarcastic English completion phrases per project. Do not claim unverified results. "
        "Pass proposals to glados.py renew. Empty inspected context may use []."
    )


def hook(vault, config, agent, payload):
    if not isinstance(payload, dict):
        raise TypeError("Hook input must be an object")
    event = payload.get("hook_event_name") or payload.get("event")
    if event in ("UserPromptSubmit", "pre_llm_call"):
        context = request(vault, config, agent)
        if agent == "hermes":
            return {"context": context} if context else {}
        return (
            {
                "hookSpecificOutput": {
                    "hookEventName": "UserPromptSubmit",
                    "additionalContext": context,
                }
            }
            if context
            else {}
        )
    if event == "SessionStart" and agent in ("codex", "opencode"):
        if payload.get("source") not in ("compact", "clear"):
            speak(
                vault, config, agent, payload.get("cwd"), payload.get("session_id"), event="start"
            )
    elif event == "Failure" and agent in ("codex", "opencode"):
        speak(vault, config, agent, payload.get("cwd"), payload.get("session_id"), event="failure")
    elif event == "PermissionRequest" and agent in ("codex", "opencode"):
        speak(
            vault, config, agent, payload.get("cwd"), payload.get("session_id"), event="permission"
        )
    elif (
        event == "PreToolUse"
        and agent in ("codex", "opencode")
        and isinstance(payload.get("tool_name"), str)
        and re.search(INPUT_TOOLS, payload["tool_name"])
    ):
        speak(vault, config, agent, payload.get("cwd"), payload.get("session_id"), event="input")
    elif event in ("Stop", "post_llm_call") and not payload.get("stop_hook_active"):
        speak(vault, config, agent, payload.get("cwd"), payload.get("session_id"))
    return {}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--vault", default=str(Path.home() / ".vaults/amgmt"))
    parser.add_argument("--agent", choices=AGENTS, required=True)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("validate", "due", "request", "hook", "renew-alerts"):
        sub.add_parser(name)
    renewal = sub.add_parser("renew")
    renewal.add_argument("project")
    renewal.add_argument("--force", action="store_true", help="Explicitly replace today's phrases")
    playback = sub.add_parser("speak")
    playback.add_argument("--cwd", required=True)
    playback.add_argument("--session", required=True)
    control = sub.add_parser("voice", help="Pause, resume or inspect local voice notifications")
    control.add_argument("action", choices=("pause", "resume", "status"))
    args = parser.parse_args()
    vault, config = config_at(args.vault)
    if args.command == "validate":
        catalog_at(vault, config)
        alerts_at(vault)
        print("Configuration and catalog are valid.")
    elif args.command == "due":
        print(json.dumps(due(vault, config, args.agent)))
    elif args.command == "request":
        print(request(vault, config, args.agent))
    elif args.command == "renew":
        print(renew(vault, args.agent, args.project, json.load(sys.stdin), force=args.force))
    elif args.command == "hook":
        print(json.dumps(hook(vault, config, args.agent, json.load(sys.stdin))))
    elif args.command == "renew-alerts":
        renew_alerts(vault, json.load(sys.stdin))
    elif args.command == "voice":
        print(voice(vault, args.action))
    else:
        speak(vault, config, args.agent, args.cwd, args.session)


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        TypeError,
        ValidationError,
        yaml.YAMLError,
        subprocess.SubprocessError,
    ) as error:
        print(
            f"GLaDOS: {type(error).__name__}; check configuration, catalog and runtime prerequisites.",
            file=sys.stderr,
        )
        sys.exit(1)
