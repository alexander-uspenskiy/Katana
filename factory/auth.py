"""Katana authentication: how the agents sign in to Claude, and the API keys kept in the system secret store.

Agents sign in with the Claude subscription (the default) or an Anthropic API key. The choice is shared by
every project and lives in ~/.katana/auth.json. API keys never touch a file: they are generic
passwords under the service "katana", one per provider, in the macOS login keychain, Windows Credential
Manager or the Linux keyring (see plat.py). On macOS the `security` command gets each secret on stdin, so it
never shows in the process list, and agents may not run `security`.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path

import plat
import projects

REPO = Path(__file__).resolve().parent.parent
AUTH_PATH = projects.USER_DIR / "auth.json"
KEYCHAIN_SERVICE = "katana"
METHODS = ("subscription", "api_key", "atom")
ATOM_DEFAULT = {"url": "http://127.0.0.1:8080", "model": "qwen3.8-27b"}  # Atom's llama-server (Anthropic-compatible /v1/messages)

# Providers whose keys Katana stores. Only the Anthropic key is used today, and only in API key mode.
PROVIDERS = {
    "anthropic": {"title": "Anthropic (Claude API)", "env": "ANTHROPIC_API_KEY", "prefix": "sk-ant-",
                  "console": "https://console.anthropic.com/settings/keys"},
    "openai": {"title": "OpenAI", "env": "OPENAI_API_KEY", "prefix": "sk-",
               "console": "https://platform.openai.com/api-keys"},
    "gemini": {"title": "Google Gemini", "env": "GEMINI_API_KEY", "prefix": "",
               "console": "https://aistudio.google.com/apikey"},
}
KEY_PATTERN = re.compile(r"^[A-Za-z0-9_\-.:+/=]{16,512}$")

# Any of these would make the CLI bill an API account instead of the subscription.
API_ENV_VARS = (
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_SIMPLE",
)
_status_cache = {"at": 0.0, "value": None}


# ---------------------------------------------------------------- claude CLI

def find_claude() -> str:
    if plat.IS_WIN:  # prefer the native claude.exe: a .cmd shim would pass the prompts through cmd.exe
        candidates = [os.environ.get("KATANA_CLAUDE_BIN"), shutil.which("claude.exe"),
                      str(Path.home() / ".local/bin/claude.exe"), shutil.which("claude")]
    else:
        candidates = [os.environ.get("KATANA_CLAUDE_BIN"), shutil.which("claude"),
                      str(Path.home() / ".local/bin/claude")]
    # Fallback: the CLI bundled with the Claude desktop app, newest version first.
    bundled = glob.glob(str(Path.home() / "Library/Application Support/Claude/claude-code/*/*"
                                          "/claude.app/Contents/MacOS/claude"))
    version = lambda p: [int(x) for x in re.findall(r"\d+", Path(p).parents[4].name)]
    candidates += sorted(bundled, key=version, reverse=True)
    for c in candidates:
        if c and os.access(c, os.X_OK):
            return native_claude(c)
    raise SystemExit("Claude Code CLI not found. Install it or set KATANA_CLAUDE_BIN.")


def native_claude(path: str) -> str:
    """On Windows an npm install puts a claude.cmd shim on PATH, which would pass every prompt through cmd.exe.
    Returns the claude.exe next to it when there is one, so the CLI is started directly."""
    if plat.IS_WIN and path.lower().endswith((".cmd", ".bat")):
        exe = Path(path).parent / "node_modules/@anthropic-ai/claude-code/bin/claude.exe"
        if exe.is_file():
            return str(exe)
    return path


def subscription_env() -> dict:
    """This process's environment without any API or provider variables. Gate commands get this."""
    return {k: v for k, v in os.environ.items() if k not in API_ENV_VARS}


def agent_env() -> dict:
    """The environment for agent CLI calls: the subscription env, plus the Anthropic key in API key mode."""
    env = subscription_env()
    if method() == "atom":
        a = atom_config()
        env.update(ANTHROPIC_BASE_URL=a["url"], ANTHROPIC_AUTH_TOKEN="atom-local", ANTHROPIC_MODEL=a["model"],
                   ANTHROPIC_DEFAULT_OPUS_MODEL=a["model"], ANTHROPIC_DEFAULT_SONNET_MODEL=a["model"],
                   ANTHROPIC_DEFAULT_HAIKU_MODEL=a["model"], ANTHROPIC_SMALL_FAST_MODEL=a["model"],
                   CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
                   # The CLI assumes a 200k window for an unknown model; tell it the server's real one so
                   # auto-compact keeps each call inside a llama-server slot.
                   CLAUDE_CODE_MAX_CONTEXT_TOKENS=str(atom_context(a["url"])))
    elif method() == "api_key":
        key = get_key("anthropic")
        if key:
            env["ANTHROPIC_API_KEY"] = key
    return env


def claude_login(claude: str) -> dict:
    """`claude auth status` for the subscription login, without API variables. Empty dict if unreadable."""
    try:
        out = subprocess.run([claude, "auth", "status", "--json"], capture_output=True, text=True,
                             env=subscription_env(), timeout=60)
        return json.loads(out.stdout)
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {}


def check(claude: str) -> dict:
    """Before a scan: makes sure the agents can sign in. Returns what the heartbeat records."""
    if method() == "atom":
        a = atom_config()
        error = atom_probe(a["url"])
        if error:
            raise SystemExit(f"Agents are set to use Atom at {a['url']}, but it isn't reachable ({error}). "
                             "Start it with `ops/start.sh` in the Atom project, or switch the sign-in method.")
        return {"mode": "atom", "method": "atom", "subscription": None, "key": None, "atom": a}
    if method() == "api_key":
        key = get_key("anthropic")
        if not key:
            raise SystemExit("Agents are set to use an Anthropic API key, but none is saved. Add one in "
                             "Settings → Authentication, or switch back to the subscription.")
        return {"mode": "api_key", "method": "api_key", "subscription": None, "key": hint(key)}
    status = claude_login(claude)
    if not status:
        raise SystemExit("Could not read auth status from the Claude CLI.")
    if not status.get("loggedIn") or not status.get("subscriptionType"):
        raise SystemExit("Not logged in with a Claude subscription. Run `claude auth login` "
                         "(or `claude setup-token` and set CLAUDE_CODE_OAUTH_TOKEN), or add an Anthropic "
                         "API key in Settings → Authentication.")
    return {"mode": "subscription", "subscription": status.get("subscriptionType"),
            "method": status.get("authMethod")}


# ---------------------------------------------------------------- sign-in method

def method() -> str:
    try:
        value = json.loads(AUTH_PATH.read_text()).get("claude")
    except (OSError, json.JSONDecodeError, AttributeError):
        value = None
    return value if value in METHODS else "subscription"


def _read() -> dict:
    try:
        data = json.loads(AUTH_PATH.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _write(data: dict) -> None:
    AUTH_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = AUTH_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n")
    tmp.replace(AUTH_PATH)
    _status_cache["at"] = 0


def set_method(value: str) -> None:
    _write(dict(_read(), claude=value))


def atom_config() -> dict:
    """Where Atom's model server is: {"url", "model"}. The URL has no /v1: the CLI adds /v1/messages itself."""
    saved = _read().get("atom")
    saved = saved if isinstance(saved, dict) else {}
    return {k: str(saved.get(k) or v) for k, v in ATOM_DEFAULT.items()}


def set_atom_config(url: str, model: str) -> str | None:
    """Saves Atom's address and model name. Returns an error message, or None."""
    url, model = url.strip().rstrip("/"), model.strip()
    if url.endswith("/v1"):
        url = url[:-3]
    if not re.match(r"^https?://[^\s/]+(:\d+)?$", url):
        return "Atom's address should look like http://127.0.0.1:8080."
    if not re.match(r"^[A-Za-z0-9_.:\-/]{1,100}$", model):
        return "The model name can only use letters, digits and . _ : - /"
    _write(dict(_read(), atom={"url": url, "model": model}))
    return None


def atom_context(url: str) -> int:
    """Tokens one llama-server slot can hold (the smallest slot's n_ctx from /slots), 32768 if it can't be read."""
    import urllib.request
    try:
        with urllib.request.urlopen(url + "/slots", timeout=3) as r:
            sizes = [int(s["n_ctx"]) for s in json.load(r) if s.get("n_ctx")]
        return min(sizes) if sizes else 32768
    except Exception:
        return 32768


def atom_probe(url: str) -> str | None:
    """None when Atom's model server answers on /v1/models, else a short reason."""
    import urllib.request
    try:
        with urllib.request.urlopen(url + "/v1/models", timeout=3) as r:
            return None if r.status == 200 else f"HTTP {r.status}"
    except Exception as e:  # unreachable, refused, timeout
        return str(getattr(e, "reason", e))


# ---------------------------------------------------------------- secret store

def get_key(provider: str) -> str | None:
    return plat.secret_get(KEYCHAIN_SERVICE, provider)


def set_key(provider: str, key: str) -> str | None:
    """Saves or replaces a provider's key. Returns an error message, or None."""
    if provider not in PROVIDERS:
        return "Unknown provider."
    key = key.strip()
    if not KEY_PATTERN.match(key):
        return "That doesn't look like an API key: paste the whole key, with no spaces."
    # KEY_PATTERN keeps quotes and spaces out of the key, which plat.secret_set relies on.
    error = plat.secret_set(KEYCHAIN_SERVICE, provider, f"Katana: {PROVIDERS[provider]['title']}", key)
    _status_cache["at"] = 0
    return error


def delete_key(provider: str) -> None:
    plat.secret_delete(KEYCHAIN_SERVICE, provider)
    _status_cache["at"] = 0


def hint(key: str | None) -> str | None:
    return "…" + key[-4:] if key else None


# ---------------------------------------------------------------- status for the dashboard

def status(fresh: bool = False) -> dict:
    """The sign-in method, the subscription login, each provider's key (only its last 4 characters) and
    whether the agents can sign in. Cached for 30 seconds."""
    if not fresh and _status_cache["value"] and time.time() - _status_cache["at"] < 30:
        return _status_cache["value"]
    try:
        cli, cli_error = find_claude(), None
    except SystemExit as e:
        cli, cli_error = None, str(e)
    login = claude_login(cli) if cli else {}
    subscribed = bool(login.get("loggedIn") and login.get("subscriptionType"))
    providers = []
    for pid, p in PROVIDERS.items():
        key = get_key(pid)
        providers.append(dict(p, id=pid, saved=bool(key), hint=hint(key), env_set=bool(os.environ.get(p["env"]))))
    mode = method()
    has_api_key = providers[0]["saved"]
    atom = atom_config()
    atom_error = atom_probe(atom["url"]) if mode == "atom" else None
    if not cli:
        ready, message = False, cli_error
    elif mode == "atom":
        ready = atom_error is None
        message = f"Agents use Atom's local model {atom['model']} at {atom['url']}, with no per-token cost." if ready \
            else f"Atom isn't reachable at {atom['url']} ({atom_error}). Start it with ops/start.sh in the Atom project."
    elif mode == "api_key":
        ready = has_api_key
        message = "Agents use your Anthropic API key, billed per token." if ready \
            else "API key needed: agents are set to use an Anthropic API key, but none is saved."
    else:
        ready = subscribed
        message = f"Agents use your Claude {login['subscriptionType'].capitalize()} subscription." if ready \
            else "Not signed in to a Claude subscription. Run claude auth login, or add an Anthropic API key " \
                 "and switch agents to it."
    value = {"method": mode, "methods": list(METHODS), "atom": atom, "ready": ready, "message": message, "cli": cli,
             "claude": {"logged_in": bool(login.get("loggedIn")), "subscription": login.get("subscriptionType"),
                        "auth_method": login.get("authMethod"), "email": login.get("email"),
                        "org": login.get("orgName")},
             "providers": providers, "keychain_service": KEYCHAIN_SERVICE,
             "key_store": plat.secret_store_name(),
             "env_vars": [v for v in API_ENV_VARS if os.environ.get(v)]}
    _status_cache.update(at=time.time(), value=value)
    return value
