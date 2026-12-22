#!/usr/bin/env python3
"""Add one previously unused programming or general joke to the profile README."""
from __future__ import annotations

import hashlib
import html
import json
import re
import unicodedata
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
HISTORY = ROOT / "assets" / "joke-hashes.json"
START, END = "<!-- joke:start -->", "<!-- joke:end -->"
HEADERS = {"Accept": "application/json", "User-Agent": "jay23606-profile-joke/1.0"}

# Prefer programming material. General jokes are only consulted after these sources
# fail or return jokes that already appear in the repository's history.
PROGRAMMING_SOURCES = [
    ("JokeAPI Programming", "https://v2.jokeapi.dev/joke/Programming?blacklistFlags=nsfw,religious,political,racist,sexist,explicit"),
    ("Geek Jokes", "https://geek-jokes.sameerkumar.website/api?format=json"),
    ("Chuck Norris dev", "https://api.chucknorris.io/jokes/random?category=dev"),
]
GENERAL_SOURCES = [
    ("JokeAPI Misc", "https://v2.jokeapi.dev/joke/Misc,Pun?blacklistFlags=nsfw,religious,political,racist,sexist,explicit"),
    ("icanhazdadjoke", "https://icanhazdadjoke.com/"),
]

# Offline reserve keeps the daily workflow useful during API outages or when every
# remote source serves duplicates. Hashes still prevent reuse.
PROGRAMMING_RESERVE = [
    "Why do programmers prefer dark mode? Because light attracts bugs.",
    "A SQL query walks into a bar, walks up to two tables, and asks: Can I join you?",
    "Why was the JavaScript developer sad? They didn't Node how to Express themselves.",
    "There are 10 kinds of people: those who understand binary and those who don't.",
    "Why did the developer go broke? They used up all their cache.",
    "A programmer's favorite place to hang out is Foo Bar.",
    "Why do programmers hate nature? It has too many bugs.",
    "The programmer got stuck in the shower because the instructions said: lather, rinse, repeat.",
    "Why did the function break up with the loop? It needed more space to return.",
    "I changed my password to incorrect. Now the computer reminds me whenever I get it wrong.",
    "Why was the computer cold? It left its Windows open.",
    "A byte walks into a bar and orders a nibble.",
]
GENERAL_RESERVE = [
    "I told my suitcase there would be no vacation this year. Now I'm dealing with emotional baggage.",
    "I used to be addicted to soap, but I'm clean now.",
    "I wondered why the baseball was getting bigger. Then it hit me.",
    "What do you call a sleeping bull? A bulldozer.",
]


def normalize(joke: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", joke).casefold().split())


def digest(joke: str) -> str:
    return hashlib.sha256(normalize(joke).encode("utf-8")).hexdigest()


def extract(payload: object) -> str | None:
    if isinstance(payload, list):
        return extract(payload[0]) if payload else None
    if not isinstance(payload, dict):
        return None
    if payload.get("error") is True:
        return None
    if payload.get("joke"):
        return str(payload["joke"])
    if payload.get("value"):
        return str(payload["value"])
    setup = payload.get("setup") or payload.get("question")
    delivery = payload.get("delivery") or payload.get("punchline")
    if setup and delivery:
        return f"{setup}\n{delivery}"
    return None


def fetch(name: str, url: str) -> str | None:
    try:
        request = urllib.request.Request(url, headers=HEADERS)
        with urllib.request.urlopen(request, timeout=8) as response:
            payload = json.loads(response.read(64_000).decode("utf-8"))
        joke = extract(payload)
        if joke:
            print(f"Received a candidate from {name}.")
            return joke.strip()
        print(f"{name} returned no supported joke format.")
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
        print(f"{name} unavailable: {exc}.")
    return None


def choose_joke(used: set[str]) -> tuple[str, str] | None:
    for category, sources, reserve in (
        ("programming", PROGRAMMING_SOURCES, PROGRAMMING_RESERVE),
        ("general", GENERAL_SOURCES, GENERAL_RESERVE),
    ):
        for name, url in sources:
            # A second sample from the random services helps when their first answer
            # is already used. Bound calls so an outage cannot stall the workflow.
            for _ in range(2):
                joke = fetch(name, url)
                if joke and digest(joke) not in used:
                    return joke, f"{name} ({category})"
                if joke:
                    print(f"{name} returned a joke already used; trying another.")
        for joke in reserve:
            if digest(joke) not in used:
                return joke, f"built-in {category} reserve"
    return None


def escape_markdown(text: str) -> str:
    safe = html.escape(text, quote=False)
    return re.sub(r"([\\`*_{}\[\]()#+.!|>-])", r"\\\1", safe).replace("\n", "<br>")


def main() -> None:
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    if HISTORY.exists():
        data = json.loads(HISTORY.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("hashes"), list):
            raise RuntimeError("joke hash history has an unsupported format")
        used = {str(value) for value in data["hashes"]}
    else:
        data, used = {"version": 1, "hashes": []}, set()

    selected = choose_joke(used)
    if not selected:
        print("No unused joke remains in the configured sources or reserve; leaving README unchanged.")
        return
    joke, source = selected
    joke_hash = digest(joke)
    data["hashes"] = [*data["hashes"], joke_hash]
    HISTORY.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")

    text = README.read_text(encoding="utf-8")
    section = f"{START}\n### A little joke\n\n> {escape_markdown(joke)}\n\n_Source: {escape_markdown(source)}._\n{END}"
    marker = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
    if marker.search(text):
        text = marker.sub(lambda _: section, text, count=1)
    else:
        text = text.rstrip() + "\n\n" + section + "\n"
    README.write_text(text, encoding="utf-8")
    print(f"Added one new {source} joke; {len(data['hashes'])} unique jokes recorded.")


if __name__ == "__main__":
    main()
