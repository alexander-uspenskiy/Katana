"""What the agents run on, per sign-in method: the model each tier resolves to, whether effort has any effect, and the
context window. The plan names Claude tiers (fable, opus, sonnet, haiku) and efforts (low .. max); this module says
what those mean for the provider in use, so the dashboard shows the real model and hides controls that do nothing.

  subscription, api_key   native Claude: every tier is itself, effort is honoured.
  atom                    a local model served by Atom. Tiers resolve to the models chosen in Settings (by default all
                          to one). Effort is honoured only through Atom's Anthropic adapter, which turns the CLI's
                          effort into the model's reasoning_effort; without the adapter it is ignored, so Katana
                          leaves `--effort` off.

Models for Atom are discovered, not typed: Atom's own API lists its profiles (running or not, with their address), and
llama-server's /v1/models is the fallback when Atom's API is down.
"""
from __future__ import annotations

import json
import urllib.request

TIERS = ("fable", "opus", "sonnet", "haiku")
TIER_ROLE = {"fable": "Most capable", "opus": "Best", "sonnet": "Balanced", "haiku": "Fastest"}
EFFORTS = ["low", "medium", "high", "xhigh", "max"]


def _get(url: str, timeout: float = 3):
    with urllib.request.urlopen(url, timeout=timeout) as r:
        return json.load(r)


def discover_atom(api: str, url: str) -> dict:
    """The models Atom can serve. {"reachable", "source", "active", "models": [{id, label, running, url, ctx_train,
    ctx_per_slot}], "error"}. `id` is the alias to send as the model name, `url` the llama-server to talk to."""
    out: dict = {"reachable": False, "source": None, "active": None, "models": [], "error": None}
    try:
        data = _get(f"{api}/api/models")
        out.update(reachable=True, source="atom", active=None)
        for m in data.get("models", []):
            out["models"].append({"id": m["model"], "label": m.get("label") or m["model"], "running": bool(m.get("running")),
                                  "installed": bool(m.get("installed")), "profile": m.get("id"),
                                  "url": str(m.get("base_url", "")).removesuffix("/v1"), "ctx_train": None,
                                  "ctx_per_slot": None})
            if m.get("active"):
                out["active"] = m["model"]
        try:
            ctx = _get(f"{api}/api/llm/context")
            card, live = ctx.get("card") or {}, (ctx.get("live") or {}).get("ctx_per_slot")
            for m in out["models"]:
                if m["profile"] == ctx.get("profile"):
                    m["ctx_train"], m["ctx_per_slot"] = card.get("ctx_train"), live or card.get("ctx_per_slot")
        except Exception:  # noqa: BLE001 - older Atom without the context API
            pass
        return out
    except Exception as e:  # noqa: BLE001
        out["error"] = f"Atom's API is not reachable at {api} ({getattr(e, 'reason', e)})"
    try:        # fall back to the model server itself
        data = _get(f"{url}/v1/models")
        for m in data.get("data", []):
            meta = m.get("meta") or {}
            out["models"].append({"id": m["id"], "label": m["id"], "running": True, "installed": True, "profile": None,
                                  "url": url, "ctx_train": meta.get("n_ctx_train"), "ctx_per_slot": None})
        out.update(reachable=bool(out["models"]), source="llama-server", active=out["models"][0]["id"] if out["models"] else None)
    except Exception as e:  # noqa: BLE001
        out["error"] = (out["error"] or "") + f"; llama-server not reachable at {url} ({getattr(e, 'reason', e)})"
    return out


def describe(method: str, atom: dict, discovery: dict | None = None) -> dict:
    """The provider as the dashboard shows it: tiers (tier → model), effort support, context window, models."""
    if method != "atom":
        native = {t: t for t in TIERS}
        return {"id": method, "title": "Claude", "tiers": [{"tier": t, "role": TIER_ROLE[t], "model": native[t]} for t in TIERS],
                "effort": {"supported": True, "via": "native", "levels": EFFORTS}, "context": None, "models": [],
                "note": None, "timeout_factor": 1}
    disc = discovery if discovery is not None else discover_atom(atom["api"], atom["url"])
    chosen = next((m for m in disc["models"] if m["id"] == atom["model"]), None)
    tiers = [{"tier": t, "role": TIER_ROLE[t], "model": atom["tiers"].get(t) or atom["model"]} for t in TIERS]
    if atom["adapter"]:
        effort = {"supported": True, "via": "adapter", "levels": EFFORTS,
                  "note": "Effort is translated by Atom's adapter into the model's reasoning effort."}
    else:
        effort = {"supported": False, "via": "none", "levels": [],
                  "note": "The local model ignores effort without Atom's adapter, so Katana does not send it."}
    return {"id": "atom", "title": "Atom (local model)", "tiers": tiers, "effort": effort,
            "context": (chosen or {}).get("ctx_per_slot"), "ctx_train": (chosen or {}).get("ctx_train"),
            "models": disc["models"], "discovery": {k: disc[k] for k in ("reachable", "source", "active", "error")},
            "note": None, "timeout_factor": 3}
