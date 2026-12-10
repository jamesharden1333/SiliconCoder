"""One Responses API request; the parent owns retries, validation and cancellation."""
from __future__ import annotations
import argparse
import json
import os
from pathlib import Path
import re
import shlex
import sys
import urllib.error
import urllib.request

DEFAULTS = {'model': 'gpt-6-astra', 'reasoning_effort': 'medium',
            'base_url': 'https://api.openai.com/v1', 'api_key_env': 'OPENAI_API_KEY'}


def validate_config(config):
    if not isinstance(config, dict):
        raise ValueError('model_api must be an object')
    unknown = set(config) - (set(DEFAULTS) | {'env_file', 'max_output_tokens', 'http_headers'})
    if unknown:
        raise ValueError('Unsupported model_api fields: ' + ', '.join(sorted(unknown)))
    result = {**DEFAULTS, **config}
    for key in DEFAULTS:
        if not isinstance(result[key], str) or not result[key].strip():
            raise ValueError('Invalid model_api.' + key)
    if result['reasoning_effort'] not in {'low', 'medium', 'high', 'xhigh'}:
        raise ValueError('Unsupported reasoning_effort')
    if not re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]*', result['api_key_env']):
        raise ValueError('Invalid api_key_env')
    from urllib.parse import urlsplit
    url = urlsplit(result['base_url'])
    if url.scheme not in {'https', 'http'} or not url.netloc or url.username or url.password or url.query or url.fragment:
        raise ValueError('base_url must be an HTTP(S) endpoint without credentials/query/fragment')
    result['base_url'] = result['base_url'].rstrip('/')
    headers = result.get('http_headers', {})
    if not isinstance(headers, dict) or any(
        not isinstance(k, str) or k.lower() not in {'user-agent', 'originator'} or
        not isinstance(v, str) or not v.strip() or '\r' in v or '\n' in v
        for k, v in headers.items()
    ):
        raise ValueError('http_headers supports only nonempty User-Agent/originator values')
    if 'env_file' in result and (not isinstance(result['env_file'], str) or not Path(result['env_file']).is_absolute()):
        raise ValueError('model_api.env_file must be an absolute path')
    if 'max_output_tokens' in result and (type(result['max_output_tokens']) is not int or result['max_output_tokens'] < 1):
        raise ValueError('max_output_tokens must be a positive integer')
    return result


def api_job_key(key, config):
    import hashlib
    identity = hashlib.sha256(json.dumps(validate_config(config), sort_keys=True).encode()).hexdigest()[:16]
    return key + '-api-' + identity


def resolve_credentials(config):
    config = validate_config(config)
    name = config['api_key_env']
    key = os.environ.get(name)
    if not key and config.get('env_file'):
        for line in Path(config['env_file']).read_text().splitlines():
            parts = shlex.split(line, comments=True)
            if parts and parts[0] == 'export':
                parts = parts[1:]
            if len(parts) == 1 and parts[0].startswith(name + '='):
                key = parts[0].split('=', 1)[1]
    if not key:
        raise ValueError('Missing API credential: ' + name)
    return key


def request_payload(config, prompt):
    payload = {'model': config['model'], 'input': prompt,
               'reasoning': {'effort': config['reasoning_effort']},
               'text': {'format': {'type': 'json_object'}}, 'store': False}
    if 'max_output_tokens' in config:
        payload['max_output_tokens'] = config['max_output_tokens']
    return payload


def response_text(response):
    if response.get('status') != 'completed':
        raise ValueError('Response did not complete: ' + json.dumps({
            'status': response.get('status'), 'details': response.get('incomplete_details'),
            'error': response.get('error')}, ensure_ascii=False))
    chunks = []
    for item in response.get('output', []):
        if item.get('type') != 'message':
            continue
        for content in item.get('content', []):
            if content.get('type') == 'refusal':
                raise ValueError('Model refused the request')
            if content.get('type') == 'output_text':
                chunks.append(content['text'])
    if not chunks or not ''.join(chunks).strip():
        raise ValueError('Response contains no output_text')
    return ''.join(chunks)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', type=Path, required=True)
    parser.add_argument('--output-last-message', type=Path, required=True)
    parser.add_argument('--timeout', type=float, required=True)
    args = parser.parse_args()
    final = args.output_last_message
    prefix = final.with_suffix('').with_suffix('')
    key = None
    try:
        config = validate_config(json.loads(args.config.read_text()))
        key = resolve_credentials(config)
        payload = request_payload(config, sys.stdin.read())
        request = urllib.request.Request(config['base_url'] + '/responses',
            data=json.dumps(payload).encode(), headers={
                'Authorization': 'Bearer ' + key, 'Content-Type': 'application/json',
                **config.get('http_headers', {})})
        try:
            with urllib.request.urlopen(request, timeout=args.timeout) as stream:
                response = json.load(stream)
        except urllib.error.HTTPError as exc:
            # Surface provider diagnostics for regeneration; never persist a credential.
            detail = exc.read(4096).decode(errors='replace').replace(key, '<redacted>')
            raise RuntimeError('HTTP %s: %s' % (exc.code, detail)) from None
        safe_response = json.dumps(response, ensure_ascii=False).replace(key, '<redacted>')
        prefix.with_suffix('.response.json').write_text(safe_response + '\n')
        print(json.dumps({'type': 'api.completed', 'model': response.get('model', config['model']),
                          'status': response.get('status'), 'usage': response.get('usage', {})}), flush=True)
        final.write_text(response_text(response))
    except Exception as exc:
        message = str(exc)
        if key:
            message = message.replace(key, '<redacted>')
        prefix.with_suffix('.error.json').write_text(json.dumps({'message': message}) + '\n')
        print(message, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
