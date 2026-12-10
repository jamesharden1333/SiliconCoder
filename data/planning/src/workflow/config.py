"""Resolve generic workflow settings and an external input context."""
from __future__ import annotations
import copy
import hashlib
import json
from pathlib import Path
import re
import sys

BASE = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(BASE / 'src'))
from software_context import resolve_software_profile
from run_codex_batch_plans import KINDS


def merge(base, override):
    value = copy.deepcopy(base)
    for key, item in override.items():
        value[key] = merge(value[key], item) if isinstance(item, dict) and isinstance(value.get(key), dict) else copy.deepcopy(item)
    return value


def load_config(path):
    path = Path(path).resolve()
    profile = json.loads(path.read_text())
    common = profile.pop('extends', None)
    config = merge(json.loads((path.parent / common).resolve().read_text()), profile) if common else profile
    context = config.pop('context_profile', None)
    if context:
        config['software'] = json.loads((path.parent / context).resolve().read_text())
    backend = config.get('model_backend', 'openai_api' if config.get('model_api') is not None else 'codex')
    if backend not in {'codex', 'openai_api'}:
        raise ValueError('model_backend must be codex or openai_api')
    config['model_backend'] = backend
    if backend == 'openai_api':
        from execution.responses_worker import validate_config
        config['model_api'] = validate_config(config.get('model_api') or {})
    else:
        config['model_api'] = None
        config.setdefault('codex', 'codex')
        if not isinstance(config['codex'], str) or not config['codex']:
            raise ValueError('codex must name an executable')
    info = config['software'] = resolve_software_profile(config['software'])
    name = info['name']
    if not re.fullmatch(r'[a-z][a-z0-9_]*', name): raise ValueError('Invalid software name')
    info['source_root'] = str((BASE / info['source_root']).resolve())
    if info.get('prefilter_artifacts'):
        info['prefilter_artifacts'] = str((BASE / info['prefilter_artifacts']).resolve())
    if info.get('summary_cache'):
        info['summary_cache'] = str((BASE / info['summary_cache']).resolve())
    output = config.get('run_root', 'work/{software}/workflow')
    config['run_root'] = str((BASE / output.format(software=name)).resolve())
    if Path(config['run_root']).is_relative_to(Path(info['source_root'])):
        raise ValueError('Run directory must not be inside source root')
    summary_config = config.get('summary_config', 'config.summary-generation.json')
    config['summary_config'] = str((BASE / summary_config).resolve())
    mode = config.setdefault('selection_mode', 'quota')
    # Retain old values in fingerprints for resume compatibility; execution now always uses 3.
    if 'invalid_generation_limit' in config:
        limit = config['invalid_generation_limit']
        if type(limit) is not int or not 1 <= limit <= 10:
            raise ValueError('invalid_generation_limit must be an integer between 1 and 10')
    if mode not in {'quota', 'available'}: raise ValueError('Unknown selection_mode')
    if type(config.get('balance_routing', False)) is not bool:
        raise ValueError('balance_routing must be a boolean')
    if type(config.get('existing_summaries_only', False)) is not bool: raise ValueError('existing_summaries_only must be boolean')
    if type(config.get('defer_filtered_review', False)) is not bool: raise ValueError('defer_filtered_review must be boolean')
    if config.get('existing_summaries_only') and not info.get('summary_cache'): raise ValueError('existing_summaries_only requires summary_cache')
    if mode == 'available': config['targets'] = None
    targets = config['targets']
    if mode == 'quota' and (not isinstance(targets, dict) or set(targets) != set(KINDS) or any(type(v) is not int or v < 1 for v in targets.values())):
        raise ValueError('All four task quotas must be positive integers')
    for key in ('filter', 'summary', 'model'):
        if type(config['workers'][key]) is not int or config['workers'][key] < 1: raise ValueError('Invalid worker count')
    for key in ('minimum_code_lines', 'model_timeout', 'source_chars', 'routing_batch_size', 'planning_batch_size', 'taxonomy_batch_size'):
        if type(config[key]) is not int or config[key] < 1: raise ValueError(f'Invalid {key}')
    for obsolete in ('quality_rounds', 'semantic_review', 'plan_generation_only', 'deliverable'):
        config.pop(obsolete, None)
    info.pop('behavioral_validation_command', None)
    return config


def fingerprint(config):
    return hashlib.sha256(json.dumps(config, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
