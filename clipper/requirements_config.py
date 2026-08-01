"""Loader for config/global_requirements.yaml.

Falls back to an embedded copy so the tool still runs (and still shows the
manual checklist) if PyYAML is missing or the file has been moved.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Optional

CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "global_requirements.yaml"

_FALLBACK: list[dict] = [
    {
        "id": "brief_compliance",
        "title": "Follow the Campaign Brief",
        "detail": "Exact content, audio, text, tags and format. REQUIRED items are non-negotiable.",
        "required": True,
        "auto_verifiable": True,
    },
    {
        "id": "engagement_rate",
        "title": "Hit 0.20% engagement rate",
        "detail": "1,000 views = 2 likes minimum.",
        "required": True,
        "auto_verifiable": False,
        "manual_note": "Depends on post performance after publishing.",
    },
    {
        "id": "likes_visible",
        "title": "Likes must be visible",
        "detail": "Hidden likes = automatic rejection.",
        "required": True,
        "auto_verifiable": False,
        "manual_note": "Account/post setting on TikTok/IG.",
    },
    {
        "id": "stay_live_30_days",
        "title": "Post must stay live 30 days",
        "detail": "Deleting early = rejection + possible ban.",
        "required": True,
        "auto_verifiable": False,
    },
    {
        "id": "audience_geography",
        "title": "Audience primarily Tier 1-2 countries",
        "detail": "30%+ Tier 3 audience = removal from Clipping Culture.",
        "required": True,
        "auto_verifiable": False,
        "manual_note": "Check your page analytics.",
    },
    {
        "id": "quality",
        "title": "Clean visuals and audio",
        "detail": "No rushed, blurry or lazy uploads.",
        "required": True,
        "auto_verifiable": True,
    },
    {
        "id": "safety",
        "title": "Safety",
        "detail": "No NSFW, no hate/harassment, no misleading claims.",
        "required": True,
        "auto_verifiable": False,
        "manual_note": "Watch every clip before submitting.",
    },
]


@dataclass
class GlobalRequirement:
    id: str
    title: str
    detail: str = ""
    required: bool = True
    auto_verifiable: bool = False
    manual_note: str = ""
    reference_url: Optional[str] = None


def load_global_requirements(path: Optional[Path] = None) -> tuple[list[GlobalRequirement], list[str]]:
    """Return (requirements, warnings)."""
    warnings: list[str] = []
    path = path or CONFIG_PATH
    raw: list[dict] = _FALLBACK

    if path.is_file():
        try:
            import yaml  # type: ignore

            data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            items = data.get("requirements")
            if isinstance(items, list) and items:
                raw = items
            else:
                warnings.append(
                    f"{path.name} has no 'requirements' list; using built-in defaults"
                )
        except ImportError:
            warnings.append("PyYAML not installed; using built-in global requirements")
        except Exception as exc:  # noqa: BLE001
            warnings.append(f"could not read {path.name} ({exc}); using built-in defaults")
    else:
        warnings.append(f"{path} not found; using built-in global requirements")

    out: list[GlobalRequirement] = []
    for item in raw:
        if not isinstance(item, dict) or "id" not in item:
            continue
        out.append(
            GlobalRequirement(
                id=str(item["id"]),
                title=str(item.get("title", item["id"])),
                detail=str(item.get("detail", "")).strip(),
                required=bool(item.get("required", True)),
                auto_verifiable=bool(item.get("auto_verifiable", False)),
                manual_note=str(item.get("manual_note", "")).strip(),
                reference_url=item.get("reference_url"),
            )
        )
    return out, warnings


def manual_checklist(requirements: list[GlobalRequirement]) -> list[GlobalRequirement]:
    """The subset that a clip file can never prove -- always manual."""
    return [r for r in requirements if not r.auto_verifiable]
