"""Filter-chain manager.

Each chain is stored as JSON metadata plus a generated standalone PipeWire
config, and runs as its own systemd user unit (pwctl-chain@<id>.service →
`pipewire -c <id>.conf`).  Swapping an HRIR regenerates the config and
restarts only that unit — the main audio graph is never interrupted.

Two kinds of chains:
  * template — fully regenerated from ChainMeta parameters
  * raw      — imported .conf kept verbatim; HRIR swap rewrites the
               convolver/spatializer `filename` fields via the SPA parser
"""

from __future__ import annotations

import json
import re
import shutil
import uuid
from dataclasses import dataclass, field, asdict
from pathlib import Path

from .. import spa_json
from . import backends, headroom, system, templates
from .config import XDG_CONFIG
from .hrir import analyze

APP_DIR = XDG_CONFIG / 'pipewire-controller'
META_DIR = APP_DIR / 'chains'
GEN_DIR = APP_DIR / 'generated'
UNIT_NAME = 'pwctl-chain@.service'
UNIT_PATH = Path.home() / '.config/systemd/user' / UNIT_NAME

UNIT_TEXT = f"""# Managed by PipeWire Controller — runs one filter chain per instance.
[Unit]
Description=PipeWire Controller filter chain: %i
After=pipewire.service
BindsTo=pipewire.service

[Service]
LockPersonality=yes
MemoryDenyWriteExecute=yes
NoNewPrivileges=yes
RestrictNamespaces=yes
SystemCallArchitectures=native
SystemCallFilter=@system-service
Type=simple
Environment=PIPEWIRE_CONFIG_DIR=%h/.config/pipewire-controller/generated
ExecStart=/usr/bin/pipewire -c %i.conf
Restart=on-failure
RestartSec=2
Slice=session.slice

[Install]
WantedBy=pipewire.service
"""


@dataclass
class ChainMeta:
    id: str
    name: str
    template: str = 'virtual-surround-7.1'   # or 'raw'
    description: str = ''
    hrir: str = ''                            # absolute path to IR/HRIR/EQ file
    hrir_channels: int = 0
    target: str = ''                          # output sink / input source name
    enabled: bool = False
    params: dict = field(default_factory=dict)

    @property
    def is_raw(self) -> bool:
        return self.template == 'raw'

    @property
    def unit(self) -> str:
        return f'pwctl-chain@{self.id}.service'

    @property
    def node_name(self) -> str:
        """The sink this chain publishes — how other objects address it.

        Source-kind templates publish `pwctl.<id>` instead (see
        `templates._source_props`), but only sinks can ever be a playback
        target, so this is the name that matters for routing.
        """
        return f'effect_input.pwctl.{self.id}'

    @property
    def conf_path(self) -> Path:
        return GEN_DIR / f'{self.id}.conf'

    @property
    def meta_path(self) -> Path:
        return META_DIR / f'{self.id}.json'


def _slug(name: str) -> str:
    s = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-') or 'chain'
    return s[:40]


def ensure_dirs():
    META_DIR.mkdir(parents=True, exist_ok=True)
    GEN_DIR.mkdir(parents=True, exist_ok=True)


def ensure_unit() -> bool:
    """Install/refresh the systemd template unit. True if it (re)wrote it."""
    UNIT_PATH.parent.mkdir(parents=True, exist_ok=True)
    if UNIT_PATH.is_file() and UNIT_PATH.read_text() == UNIT_TEXT:
        return False
    UNIT_PATH.write_text(UNIT_TEXT)
    system.daemon_reload()
    return True


def list_chains() -> list[ChainMeta]:
    ensure_dirs()
    out = []
    for f in sorted(META_DIR.glob('*.json')):
        try:
            data = json.loads(f.read_text())
            known = {k for k in ChainMeta.__dataclass_fields__}
            out.append(ChainMeta(**{k: v for k, v in data.items() if k in known}))
        except (ValueError, TypeError):
            continue
    return out


def save_meta(meta: ChainMeta):
    ensure_dirs()
    system.atomic_write(meta.meta_path, json.dumps(asdict(meta), indent=2))


def new_chain(name: str, template: str, **kw) -> ChainMeta:
    base = _slug(name)
    cid = base
    existing = {m.id for m in list_chains()}
    while cid in existing:
        cid = f'{base}-{uuid.uuid4().hex[:4]}'
    meta = ChainMeta(id=cid, name=name, template=template, **kw)
    if meta.hrir:
        info = analyze(meta.hrir)
        meta.hrir_channels = info.channels
    return meta


def stamp_gain(meta: ChainMeta) -> float | None:
    """Write the convolver gain measured from this chain's IR into `params`.

    Issue #17: at gain 1.0 every HeSuVi file measured clips, by 5 to 19 dB,
    and the right gain differs per file.  Called where a chain is created
    straight from a file without the dialog.  Writing the number into the
    chain's JSON, not moving `templates`' 1.0 default, is deliberate: a chain
    saved without a `gain` falls through to that default at render time, so
    changing it would re-gain chains people already have, silently, the next
    time anything regenerates their conf.  Returns the gain, or None when the
    file cannot be measured (the chain is then left at 1.0, as before).
    """
    if meta.is_raw:
        return None
    found, _why = headroom.check(headroom.for_template, meta.template,
                                 meta.hrir, meta.hrir_channels, 1.0)
    if found is None:
        return None
    meta.params['gain'] = found.suggested
    return found.suggested


# ------------------------------------------------------------- generation --

# A quoted filename, escaped quotes and all, that is not one of PipeWire's
# builtin IRs (/hilbert, /dirac, /ir:...).
_FILENAME_RE = re.compile(
    r'(filename\s*=\s*)"(?![/]hilbert|[/]dirac|[/]ir:)(?:[^"\\]|\\.)*"')


def _rewrite_filenames(conf_text: str, new_path: str) -> str:
    """Swap every convolver/spatializer filename in a raw conf (regex-based,
    so the user's own comments and formatting are preserved).  The new path
    is quoted the way PipeWire reads it back: a `"` or `\\` in it would
    otherwise cut the filename short or make PipeWire refuse the conf."""
    return _FILENAME_RE.sub(
        lambda m: m.group(1) + spa_json.quote(new_path), conf_text)


def generate(meta: ChainMeta):
    """(Re)write the standalone conf for this chain."""
    ensure_dirs()
    if meta.is_raw:
        raw = meta.params.get('raw_text', '')
        if meta.hrir:
            raw = _rewrite_filenames(raw, meta.hrir)
            meta.params['raw_text'] = raw
        text = _wrap_raw(raw, meta)
    else:
        text = templates.render(meta)
    spa_json.loads(text)          # sanity check before writing
    meta.conf_path.write_text(text)
    save_meta(meta)


def _wrap_raw(raw: str, meta: ChainMeta) -> str:
    """Imported drop-ins only contain context.modules; a standalone process
    also needs the base modules. Merge them if missing.

    Read leniently: the raw text may predate the strict check, and the
    rewrite below turns what PipeWire would refuse into what it accepts.
    Imports and the raw editor check strictly before text gets stored."""
    data = spa_json.loads(raw, strict=False)
    mods = data.get('context.modules')
    if not isinstance(mods, list):
        raise spa_json.SpaJsonError('no context.modules section found')
    have = {m.get('name') for m in mods if isinstance(m, dict)}
    base = templates._base_conf({})['context.modules'][:-1]
    prepend = [m for m in base if m['name'] not in have]
    if not prepend and 'context.spa-libs' in data:
        return raw           # already standalone; keep untouched
    data['context.modules'] = prepend + mods
    data.setdefault('context.spa-libs', {
        'audio.convert.*': 'audioconvert/libspa-audioconvert',
        'support.*': 'support/libspa-support'})
    data.setdefault('context.properties', {'log.level': 2})
    return spa_json.dumps(
        data, header=f'{meta.name}\nImported into PipeWire Controller.')


# -------------------------------------------------------------- lifecycle --

def apply(meta: ChainMeta) -> tuple[bool, str]:
    """Regenerate config and (re)start/stop the unit to match `enabled`."""
    try:
        generate(meta)
    except (spa_json.SpaJsonError, ValueError) as e:
        return False, f'Invalid config: {e}'
    # Pre-flight before systemd gets involved.  A conf naming a backend this
    # machine lacks is refused outright — the unit dies in ~30 ms and systemd
    # reports only "control process exited with error code", which names
    # neither the cause nor the cure (issue #15).  Checked here rather than in
    # a picker because the SOFA and rnnoise templates never go near one.
    problem = backends.explain(meta.conf_path.read_text())
    if problem:
        return False, problem
    ensure_unit()
    if meta.enabled:
        rc, _, err = system.sysctl_user('enable', '--now', meta.unit)
        if rc != 0:
            return False, err.strip() or 'failed to start unit'
        rc, _, err = system.sysctl_user('restart', meta.unit, timeout=30)
        return (rc == 0), (err.strip() if rc else '')
    rc, _, err = system.sysctl_user('disable', '--now', meta.unit)
    return True, ''


def set_enabled(meta: ChainMeta, enabled: bool) -> tuple[bool, str]:
    meta.enabled = enabled
    save_meta(meta)
    if enabled and not meta.conf_path.is_file():
        return apply(meta)
    if enabled:
        problem = backends.explain(meta.conf_path.read_text())
        if problem:
            return False, problem
    ensure_unit()
    if enabled:
        rc, _, err = system.sysctl_user('enable', '--now', meta.unit)
        return (rc == 0), (err.strip() if rc else '')
    system.sysctl_user('disable', '--now', meta.unit)
    return True, ''


def restart(meta: ChainMeta) -> tuple[bool, str]:
    rc, _, err = system.sysctl_user('restart', meta.unit, timeout=30)
    return (rc == 0), (err.strip() if rc else '')


def status(meta: ChainMeta) -> str:
    return system.unit_state(meta.unit)


def delete(meta: ChainMeta):
    system.sysctl_user('disable', '--now', meta.unit)
    for p in (meta.conf_path, meta.meta_path):
        if p.is_file():
            p.unlink()


# --------------------------------------------------------------- routing --
# Anything we publish as a sink can feed anything else we publish as a sink:
# a rack into a rack into an equalizer into a device is exactly how people
# stack processing, and PipeWire links them without complaint.  The only
# arrangement that must be refused is a ring, where audio would be fed back
# into a sink further up its own path and never reach a device.  These helpers
# are shared by chains and enhancements, so they take a plain edge map rather
# than either module's objects.

def target_edges(metas) -> dict[str, str]:
    """{sink we publish -> the node it currently feeds} for these chains."""
    return {m.node_name: m.target for m in metas}


def would_loop(node_name: str, target: str, edges: dict[str, str]) -> bool:
    """True if pointing `node_name` at `target` closes a ring.

    `edges` maps each sink we manage to the node it feeds.  A name absent from
    it ends outside our objects — a real device — which can never ring, so the
    walk stops there.  An empty target means "follow default", which also ends
    outside.
    """
    if not target:
        return False
    seen = {node_name}
    node = target
    while node:
        if node in seen:
            return True
        seen.add(node)
        node = edges.get(node, '')
    return False


def pick_targets(node_name: str, sinks: list, edges: dict[str, str]) -> list:
    """The sinks `node_name` may feed, in the order given.

    Other managed sinks stay in the list — chaining them is the point.  What
    is dropped is this object itself and any target whose own chain leads back
    here.  Pass an empty `node_name` for an object that does not exist yet.
    """
    return [n for n in sinks
            if n.name != node_name
            and not would_loop(node_name, n.name, edges)]


def clone(meta: ChainMeta) -> ChainMeta:
    dup = new_chain(f'{meta.name} copy', meta.template,
                    description=meta.description, hrir=meta.hrir,
                    target=meta.target, params=dict(meta.params))
    dup.hrir_channels = meta.hrir_channels
    dup.enabled = False
    save_meta(dup)
    return dup


# ----------------------------------------------------------------- import --

def sniff_conf(path) -> dict:
    """Inspect an existing filter-chain .conf: name + IR files it references."""
    text = Path(path).read_text(encoding='utf-8', errors='replace')
    info = {'text': text, 'name': Path(path).stem, 'irs': [], 'valid': False,
            'error': ''}
    try:
        data = spa_json.loads(text)
    except spa_json.SpaJsonError as e:
        info['error'] = str(e)
        return info
    mods = data.get('context.modules')
    if not isinstance(mods, list):
        return info
    for mod in mods:
        if not isinstance(mod, dict):
            continue
        if mod.get('name') != 'libpipewire-module-filter-chain':
            continue
        info['valid'] = True
        args = mod.get('args') or {}
        if args.get('node.description'):
            info['name'] = str(args['node.description'])
        graph = args.get('filter.graph') or {}
        for node in graph.get('nodes') or []:
            cfg = node.get('config') if isinstance(node, dict) else None
            fn = cfg.get('filename') if isinstance(cfg, dict) else None
            if isinstance(fn, str) and not fn.startswith('/hilbert') \
                    and not fn.startswith('/dirac') and not fn.startswith('/ir:'):
                if fn not in info['irs']:
                    info['irs'].append(fn)
    return info


def import_conf(path) -> ChainMeta | None:
    info = sniff_conf(path)
    if not info['valid']:
        return None
    meta = new_chain(info['name'], 'raw',
                     description=f'Imported from {path}',
                     params={'raw_text': info['text']})
    if info['irs']:
        meta.hrir = info['irs'][0]
        meta.hrir_channels = analyze(meta.hrir).channels
    generate(meta)
    return meta


def scan_importable() -> list[Path]:
    """Find existing user filter-chain drop-ins that could be imported."""
    found = []
    for d in (XDG_CONFIG / 'pipewire/filter-chain.conf.d',
              XDG_CONFIG / 'pipewire/filter-chain.conf.d/inactive',
              Path('/etc/pipewire/filter-chain.conf.d')):
        if d.is_dir():
            found += sorted(p for p in d.glob('*.conf') if p.is_file())
    return found
