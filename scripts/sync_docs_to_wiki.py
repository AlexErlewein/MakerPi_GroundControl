#!/usr/bin/env python3
"""Mirror docs/*.md into this repository's GitHub Wiki.

The docs/ folder is the single source of truth. This script generates flat wiki
pages, rewrites internal links to wiki page names, copies referenced images,
and maintains Home.md and _Sidebar.md.

Authentication:
    Set GITHUB_REPOSITORY (owner/repo) and a token with write access in one of
    WIKI_PAT, GITHUB_TOKEN or GH_TOKEN. A fine-grained PAT with "Contents:
    write" for this repository is the most reliable option for wikis.

Examples:
    python scripts/sync_docs_to_wiki.py --dry-run
    python scripts/sync_docs_to_wiki.py --output /tmp/wiki-preview
    GITHUB_REPOSITORY=owner/repo WIKI_PAT=... python scripts/sync_docs_to_wiki.py
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from pathlib import Path
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
LANGUAGES = ("de", "en")
SKIP_STEMS = {"README", "README.de", "README.en", "UPDATE_SUMMARY"}
MANIFEST_NAME = "_docs-sync-manifest.json"
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
LINK_RE = re.compile(r"(!?)\[([^\]\n]*)\]\(([^)\n]+?)(?:\s+(\"[^\"\n]*\"))?\)")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--docs-dir", type=Path, default=ROOT / "docs")
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    parser.add_argument("--default-language", choices=LANGUAGES, default="de")
    parser.add_argument(
        "--token",
        default=next(
            (
                os.environ[name]
                for name in ("WIKI_PAT", "GITHUB_TOKEN", "GH_TOKEN")
                if os.environ.get(name)
            ),
            "",
        ),
    )
    parser.add_argument(
        "--output", type=Path, help="Write files here instead of pushing"
    )
    parser.add_argument("--dry-run", action="store_true", help="Generate and discard")
    return parser.parse_args()


def discover_docs(docs_dir: Path) -> dict[str, dict[str | None, Path]]:
    """Group docs by base name and language (None = language-neutral file)."""
    groups: dict[str, dict[str | None, Path]] = defaultdict(dict)
    for path in sorted(docs_dir.glob("*.md")):
        stem = path.stem
        if stem in SKIP_STEMS:
            continue
        lang = None
        base = stem
        for candidate in LANGUAGES:
            if stem.endswith(f".{candidate}"):
                lang = candidate
                base = stem[: -(len(candidate) + 1)]
                break
        groups[base][lang] = path
    return dict(groups)


def sort_key(base: str) -> tuple[int, int, str]:
    match = re.match(r"^(\d+)-", base)
    if match:
        return (0, int(match.group(1)), base.lower())
    return (1, 9999, base.lower())


def page_name(base: str, lang: str | None, default_lang: str) -> str:
    """German-default: 00-overview / 00-overview-en; neutral files unchanged."""
    if lang is None or lang == default_lang:
        return base
    return f"{base}-{lang}"


def extract_title(path: Path, fallback: str) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("# "):
            title = re.sub(r"^[\d\s\-–—·.]+", "", line[2:].strip()).strip()
            return title or fallback
    return fallback


def find_asset(target: str, root: Path) -> Path | None:
    filename = Path(target).name
    for directory in (root / "graphics", root / "static", root / "docs", root):
        if directory.is_dir():
            found = next(directory.rglob(filename), None)
            if found and found.is_file():
                return found
    return None


def rewrite_links(
    text: str,
    source_lang: str | None,
    groups: dict[str, dict[str | None, Path]],
    default_lang: str,
    assets: dict[str, Path],
    warnings: list[str],
    repo: str,
) -> str:
    """Convert docs-relative links into links to flat wiki pages."""

    def replace(match: re.Match[str]) -> str:
        bang, label, destination, title = match.groups()
        target = destination.strip()
        if target.startswith(("#", "http://", "https://", "mailto:", "//")):
            return match.group(0)

        path, marker, fragment = target.partition("#")
        normalised = path
        for prefix in ("./", "/docs/", "docs/"):
            if normalised.startswith(prefix):
                normalised = normalised[len(prefix) :]
                break
        else:
            normalised = normalised.lstrip("/")

        stem = normalised[:-3] if normalised.endswith(".md") else normalised
        base = stem
        explicit_lang = None
        for candidate in LANGUAGES:
            if stem.endswith(f".{candidate}"):
                base = stem[: -(len(candidate) + 1)]
                explicit_lang = candidate
                break

        suffix = (marker + fragment) if marker else ""
        title_part = f" {title}" if title else ""

        if base in groups:
            available = groups[base]
            if explicit_lang in available:
                lang = explicit_lang
            elif source_lang in available:
                lang = source_lang
            elif default_lang in available:
                lang = default_lang
            elif None in available:
                lang = None
            else:
                lang = next(iter(available))
            return f"{bang}[{label}]({page_name(base, lang, default_lang)}{suffix}{title_part})"

        if Path(normalised).suffix.lower() in IMAGE_SUFFIXES:
            asset = find_asset(normalised, ROOT)
            if asset:
                assets[asset.name] = asset
                url = (
                    f"https://raw.githubusercontent.com/wiki/{repo}/{asset.name}"
                    if repo
                    else asset.name
                )
                return f"{bang}[{label}]({url}{suffix}{title_part})"

        if Path(normalised).suffix.lower() == ".md" and not base.startswith("NN-"):
            warnings.append(f"unresolved doc link: {target}")
        return match.group(0)

    return LINK_RE.sub(replace, text)


def build_pages(
    docs_dir: Path,
    default_lang: str,
    repo: str,
) -> tuple[dict[str, str], dict[str, Path], list[str]]:
    groups = discover_docs(docs_dir)
    if not groups:
        raise SystemExit(f"No markdown documents found in {docs_dir}")

    assets: dict[str, Path] = {}
    warnings: list[str] = []
    entries: list[dict[str, str]] = []
    pages: dict[str, str] = {}

    for base, translations in sorted(
        groups.items(), key=lambda item: sort_key(item[0])
    ):
        for lang, path in translations.items():
            title = extract_title(
                path, base.replace("-", " ").replace("_", " ").title()
            )
            source = path.read_text(encoding="utf-8")
            source = rewrite_links(
                source, lang, groups, default_lang, assets, warnings, repo
            )
            name = page_name(base, lang, default_lang)
            pages[f"{name}.md"] = source.rstrip() + "\n"
            entries.append(
                {
                    "title": title,
                    "page": name,
                    "lang": lang or "",
                    "base": base,
                }
            )

    other_lang = "en" if default_lang == "de" else "de"
    lang_names = {"de": "Deutsch", "en": "English"}
    sections = [
        (f"{lang_names[default_lang]} ({default_lang.upper()})", default_lang),
        (f"{lang_names[other_lang]} ({other_lang.upper()})", other_lang),
        ("Other / Sonstige", ""),
    ]

    repo_link = (
        f"[`docs/`](https://github.com/{repo}/tree/main/docs)" if repo else "`docs/`"
    )
    home = [
        "# MakerPi GroundControl Documentation",
        "",
        f"This wiki is generated from {repo_link} in the main repository. "
        "Edit the Markdown files there — changes here are overwritten by the sync job.",
        "",
    ]
    sidebar = ["# Documentation", ""]

    for heading, lang in sections:
        section_entries = [entry for entry in entries if entry["lang"] == lang]
        if not section_entries:
            continue
        home.extend([f"## {heading}", ""])
        sidebar.extend([f"## {heading}", ""])
        for entry in section_entries:
            line = f"- [{entry['title']}]({entry['page']})"
            home.append(line)
            sidebar.append(line)
        home.append("")
        sidebar.append("")

    pages["Home.md"] = "\n".join(home).rstrip() + "\n"
    pages["_Sidebar.md"] = "\n".join(sidebar).rstrip() + "\n"
    generated_files = sorted([*pages, *assets, MANIFEST_NAME])
    pages[MANIFEST_NAME] = (
        json.dumps(
            {"generated_by": "scripts/sync_docs_to_wiki.py", "files": generated_files},
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    )

    return pages, assets, warnings


def write_generated(
    target: Path,
    pages: dict[str, str],
    assets: dict[str, Path],
    source_root: Path,
) -> None:
    target.mkdir(parents=True, exist_ok=True)
    for name, content in pages.items():
        (target / name).write_text(content, encoding="utf-8")
    for name, source in assets.items():
        shutil.copyfile(source, target / name)


def run_git(
    args: list[str], cwd: Path, env: dict[str, str], token: str, check: bool = True
) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=env,
        check=False,
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        detail = f"{result.stdout}\n{result.stderr}".strip().replace(token, "***")
        hint = ""
        if "403" in detail or ("Permission" in detail and "denied" in detail):
            hint = (
                "\nHint: the token can read but not write the wiki. Store a classic PAT "
                "with the `repo` scope in the WIKI_PAT secret (fine-grained tokens often "
                "cannot write the separate wiki repository)."
            )
        raise SystemExit(f"git {' '.join(args)} failed:\n{detail}{hint}")
    return result.stdout.strip()


def push_to_wiki(
    pages: dict[str, str],
    assets: dict[str, Path],
    repo: str,
    token: str,
    source_ref: str,
    root: Path,
) -> None:
    if not repo:
        raise SystemExit("Set GITHUB_REPOSITORY=owner/repo (or pass --repo).")
    if not token:
        raise SystemExit(
            "No token found. Set WIKI_PAT (recommended), GITHUB_TOKEN or GH_TOKEN, "
            "or use --output/--dry-run to preview locally."
        )

    with tempfile.TemporaryDirectory(prefix="groundcontrol-wiki-") as tmp:
        wiki = Path(tmp) / "wiki"
        url = (
            f"https://x-access-token:{quote(token, safe='')}@github.com/{repo}.wiki.git"
        )
        env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
        result = subprocess.run(
            ["git", "clone", url, str(wiki)],
            capture_output=True,
            text=True,
            env=env,
        )
        if result.returncode != 0:
            detail = f"{result.stdout}\n{result.stderr}".strip().replace(token, "***")
            raise SystemExit(
                "Could not clone the wiki repository. Create the first wiki page in the "
                "GitHub web UI once (Wiki -> Create new page), then re-run.\n"
                f"Details: {detail}"
            )

        run_git(["config", "user.name", "docs-sync[bot]"], wiki, env, token)
        run_git(
            ["config", "user.email", "docs-sync[bot]@users.noreply.github.com"],
            wiki,
            env,
            token,
        )

        branch = run_git(
            ["symbolic-ref", "--quiet", "--short", "HEAD"],
            wiki,
            env,
            token,
            check=False,
        )
        if not branch:
            branch = "master"
            run_git(["symbolic-ref", "HEAD", f"refs/heads/{branch}"], wiki, env, token)

        manifest_path = wiki / MANIFEST_NAME
        if manifest_path.is_file():
            try:
                previous = json.loads(manifest_path.read_text(encoding="utf-8"))
                for name in previous.get("files", []):
                    old = wiki / name
                    if old.is_file():
                        old.unlink()
            except (ValueError, OSError) as exc:
                print(
                    f"Warning: could not read previous manifest: {exc}", file=sys.stderr
                )

        write_generated(wiki, pages, assets, root)
        run_git(["add", "-A"], wiki, env, token)
        changes = run_git(["status", "--porcelain"], wiki, env, token)
        if not changes:
            print("Wiki already up to date.")
            return

        run_git(["commit", "-m", f"Sync docs from {source_ref}"], wiki, env, token)
        run_git(["push", "origin", f"HEAD:{branch}"], wiki, env, token)
        print(
            f"Pushed {len(pages)} wiki pages and {len(assets)} asset(s) to {repo}/wiki."
        )


def main() -> int:
    args = parse_args()
    docs_dir = args.docs_dir.resolve()
    pages, assets, warnings = build_pages(docs_dir, args.default_language, args.repo)
    for warning in warnings:
        print(f"Warning: {warning}", file=sys.stderr)

    if args.output:
        output = args.output.resolve()
        write_generated(output, pages, assets, ROOT)
        print(f"Wrote {len(pages)} pages to {output} (no push).")
        return 0
    if args.dry_run:
        with tempfile.TemporaryDirectory(prefix="groundcontrol-wiki-preview-") as tmp:
            write_generated(Path(tmp), pages, assets, ROOT)
            print("Generated pages:")
            for name in sorted(pages):
                print(f"  {name}")
            print(f"Assets: {', '.join(sorted(assets)) or '(none)'}")
            print("Dry run complete — nothing was pushed.")
        return 0

    source_ref = os.environ.get("GITHUB_SHA") or run_git_local(
        ["rev-parse", "--short", "HEAD"]
    )
    push_to_wiki(pages, assets, args.repo, args.token, source_ref, ROOT)
    return 0


def run_git_local(args: list[str]) -> str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, capture_output=True, text=True, check=False
    )
    return result.stdout.strip() or "docs"


if __name__ == "__main__":
    raise SystemExit(main())
