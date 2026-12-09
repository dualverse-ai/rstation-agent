"""Command and environment settings for an existing native CLI login."""
from dataclasses import replace
from pathlib import Path
import json
import re


MODE_ENV = 'RSTATION_NATIVE_AUTH'
HOME_SETTINGS = frozenset('''
    HOME USER LOGNAME XDG_CONFIG_HOME XDG_DATA_HOME XDG_STATE_HOME XDG_CACHE_HOME
    XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS CODEX_HOME CLAUDE_CONFIG_DIR
    ANTIGRAVITY_APP_DATA_DIR ANTIGRAVITY_CONFIG_REL_DIR ANTIGRAVITY_GEMINI_DIR
    ANTIGRAVITY_CREDENTIAL_SCOPE AGY_CLI_FORCE_FILE_TOKEN_STORAGE
'''.split())
PROXY_SETTINGS = frozenset('HTTP_PROXY HTTPS_PROXY ALL_PROXY NO_PROXY http_proxy https_proxy all_proxy no_proxy'.split())
HELPER_SETTINGS = HOME_SETTINGS | PROXY_SETTINGS | {
    'PATH', 'LANG', 'LC_ALL', 'SSL_CERT_FILE', 'SSL_CERT_DIR', 'NODE_EXTRA_CA_CERTS',
    'CODEX_BIN_PATH', 'CLAUDE_BIN_PATH', 'ANTIGRAVITY_BIN_PATH',
}
# Native CLI inputs live in process memory. These must not be added to
# HELPER_SETTINGS, which is also the persisted coder launch allowlist.
GOOGLE_SETTINGS = frozenset("""
    GOOGLE_APPLICATION_CREDENTIALS GOOGLE_CLOUD_PROJECT GCLOUD_PROJECT
    GOOGLE_CLOUD_LOCATION GOOGLE_CLOUD_REGION GOOGLE_CLOUD_QUOTA_PROJECT
    GOOGLE_GENAI_USE_VERTEXAI GOOGLE_OAUTH_ACCESS_TOKEN GOOGLE_CREDENTIALS CLOUDSDK_AUTH_ACCESS_TOKEN
    CLOUDSDK_AUTH_ACCESS_TOKEN_FILE CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE
""".split())
FAMILY_SETTINGS = {
    'codex': frozenset("""
        OPENAI_API_KEY OPENAI_BASE_URL CODEX_API_KEY CODEX_BASE_URL
        CODEX_ACCESS_TOKEN CODEX_AUTH
    """.split()),
    'claude': frozenset("""
        ANTHROPIC_API_KEY ANTHROPIC_BASE_URL ANTHROPIC_AUTH_TOKEN ANTHROPIC_MODEL
        ANTHROPIC_CUSTOM_MODEL_OPTION CLAUDE_CODE_OAUTH_TOKEN CLAUDE_CODE_USE_BEDROCK
        CLAUDE_CODE_USE_VERTEX CLAUDE_CODE_USE_FOUNDRY CLAUDE_CODE_SUBAGENT_MODEL
        CLAUDE_CODE_EFFORT_LEVEL ANTHROPIC_VERTEX_PROJECT_ID CLOUD_ML_REGION
        ANTHROPIC_DEFAULT_OPUS_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL
        ANTHROPIC_DEFAULT_HAIKU_MODEL ANTHROPIC_SMALL_FAST_MODEL
        ANTHROPIC_FOUNDRY_API_KEY ANTHROPIC_FOUNDRY_RESOURCE
    """.split()) | GOOGLE_SETTINGS,
    'gemini': frozenset("""
        GOOGLE_API_KEY GEMINI_API_KEY GEMINI_BASE_URL GOOGLE_GEMINI_BASE_URL
        AGY_ADC_AUTH GEMINI_DEFAULT_PROJECT ANTIGRAVITY_PROJECT_ID
        AGY_LLM_GATEWAY_API_KEY AGY_LLM_GATEWAY_HEADERS AGY_LLM_GATEWAY_CLIENT_KEY
        AGY_LLM_GATEWAY_URL AGY_LLM_GATEWAY_PROXY_URL AGY_LLM_GATEWAY_CLIENT_CERT
        AGY_LLM_GATEWAY_CA_CERT
    """.split()) | GOOGLE_SETTINGS,
}
NATIVE_INPUTS = frozenset().union(*FAMILY_SETTINGS.values())
# The legacy worker short-name aliases overlap with real CLI environment names.
# The native spelling retains CLI meaning; RSTATION_WORKER_* remains Pool routing.
NATIVE_ROUTE_NAMES = NATIVE_INPUTS & {'CODEX_API_KEY', 'CODEX_BASE_URL',
                                      'GEMINI_API_KEY', 'GEMINI_BASE_URL'}
NATIVE_SECRET_INPUTS = frozenset(key for key in NATIVE_INPUTS if
    any(part in key for part in ('KEY', 'TOKEN', 'AUTH', 'HEADERS', 'CREDENTIALS'))
    and key not in {'GOOGLE_APPLICATION_CREDENTIALS', 'CLOUDSDK_AUTH_ACCESS_TOKEN_FILE',
                    'CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE', 'AGY_ADC_AUTH'})


def memory_inputs(values):
    """Select native inputs from a launcher environment, without Pool relay credentials."""
    if values.get('RSTATION_PROVIDER_RELAY'):
        return {}
    return {key: value for key, value in values.items() if key in NATIVE_INPUTS}


def auth_inputs(family, values, saved=None):
    """Bind the presence of native auth inputs without retaining their values."""
    names = sorted(key for key, value in memory_inputs(values).items()
                   if key in FAMILY_SETTINGS[family] and value.strip())
    if saved is not None and names != saved:
        raise ValueError('Saved native authentication inputs changed; restore the original CLI environment.')
    return names


def environment(original, family):
    # Keep selected-family native credentials and config, plus the ordinary
    # runtime environment. Other model-family credentials never reach the CLI.
    values = {key: value for key, value in original.items()
              if key in HOME_SETTINGS or key in PROXY_SETTINGS or
              key not in NATIVE_INPUTS and key != 'CLAUDE_CODE_SIMPLE'
              and not any(part in key.upper() for part in ('API_KEY', 'AUTH_TOKEN', 'ACCESS_TOKEN', 'BASE_URL'))
              and not key.startswith(
                  ('RSTATION_WORKER_', 'RSTATION_PROVIDER_RELAY', 'BACKUP_',
                   'CODEX_ADVANCED_', 'CODEX_NON_CODER_', 'CLAUDE_CODE_API_', 'RSTATION_FRESH_',
                   'RSTATION_GEMINI_COMPACT', 'RSTATION_CLAUDE_COMPACT', 'AGY_LLM_GATEWAY_',
                   'ANTHROPIC_DEFAULT_', 'ANTHROPIC_SMALL_FAST_'))}
    values.update({key: value for key, value in memory_inputs(original).items()
                   if key in FAMILY_SETTINGS[family]})
    values.setdefault('HOME', str(Path.home()))
    values[MODE_ENV] = '1'
    return values


def preparation_spec(spec):
    """Keep Station's API-specific command builder from interpreting native inputs."""
    if spec.env.get(MODE_ENV) != '1':
        return spec
    return replace(spec, env={key: value for key, value in spec.env.items()
                              if key not in NATIVE_INPUTS})


CONTEXT_ENV = 'RSTATION_NATIVE_GEMINI_CONTEXT'


def gemini_context(budget, saved=0):
    """Select an installed agy contextWindow preset at or above the saved budget."""
    budget = int(budget)
    if budget < 300000:
        raise ValueError('Native Gemini requires at least 300,000 context tokens.')
    required = max(budget, saved)
    for capacity in (512000, 900000):
        if capacity >= required:
            return capacity
    raise ValueError('Native Antigravity supports context presets up to 900K; choose a supported configuration.')



def model_selection(family, model):
    if family == 'gemini' and model.startswith('gemini-api://'):
        raise ValueError('Choose an Antigravity native model for native authentication.')
    return model


def reported_model(family, event):
    model = event.get('model')
    if not isinstance(model, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,199}', model):
        return None
    if (family == 'codex' and event.get('type') == 'thread.started'
            or family == 'claude' and event.get('type') == 'system' and event.get('subtype') == 'init'
            or family == 'gemini' and event.get('event') == 'init'):
        return model


def prepare_command(spec, prepared):
    if spec.env.get(MODE_ENV) != '1':
        return prepared
    command = list(prepared.command)
    if spec.backend == 'claude':
        if '--bare' in command:
            command.remove('--bare')
        index = command.index('--effort')
        del command[index:index + 2]
        command[command.index('--setting-sources') + 1] = 'user'
        if '--safe-mode' not in command:
            command.append('--safe-mode')
    if spec.backend == 'gemini':
        index = command.index('--model')
        if spec.model_name:
            command[index + 1] = spec.model_name
        else:
            del command[index:index + 2]
        capacity = int(spec.env[CONTEXT_ENV])
        command += ['--settings', json.dumps({'contextWindow': f'{capacity // 1000}K'})]
    # The API backend normally unsets OPENAI_* even in its default path.
    # Preserve the selected CLI's own configuration inputs in the actual child.
    overrides = {key: value for key, value in (prepared.env_overrides or {}).items()
                 if key not in FAMILY_SETTINGS[spec.backend]}
    return replace(prepared, command=command, env_overrides=overrides)
