# A resource dependency only gates the first Tilt update. Each subsequent
# update must pass the same database checks before any application rollout.
config.define_bool('federation')
config.define_string('env-file')
config.define_string('environment')
options = config.parse()
name = options.get('environment', '')
if not name or k8s_context() != 'k3d-' + name:
    fail('Start this checkout with make dev or make dev-federation.')
allow_k8s_contexts('k3d-' + name)
analytics_settings(False)
disable_snapshots()
docker_prune_settings(disable=True)
args = ['python3', 'deploy/kubernetes/dev.py', 'deploy', '--name', name]
deps = ['backend', 'frontend', 'deploy/kubernetes', 'deploy/Caddyfile', 'deploy/garage.toml', 'deploy/.env.schema']
if options.get('federation', False):
    args.append('--federation')
    deps += ['deploy/.env.alpha', 'deploy/.env.beta']
elif options.get('env-file', ''):
    args += ['--env-file', options['env-file']]
    deps.append(options['env-file'])
local_resource('kaede', cmd=args, deps=deps, ignore=[
    'backend/.venv', 'backend/.ruff_cache', 'backend/.pytest_cache', 'backend/.mypy_cache',
    'backend/**/__pycache__', 'frontend/node_modules', 'frontend/.svelte-kit', 'frontend/build',
    'deploy/kubernetes/__pycache__',
])
