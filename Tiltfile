def resource_name(obj):
    return obj.name + '-' + obj.namespace

# A resource dependency only gates the first Tilt update. Each subsequent
# update must pass the same database checks before any application rollout.
config.define_bool('federation')
config.define_string('env-file')
config.define_string('environment')
config.define_bool('cnpg')
config.define_string('retain-postgres')
options = config.parse()
if options.get('environment', ''):
    name = options.get('environment', '')
    if not name or k8s_context() != 'k3d-' + name:
        fail('Start this checkout with make dev or make dev-federation.')
    allow_k8s_contexts('k3d-' + name)
    analytics_settings(False)
    disable_snapshots()
    docker_prune_settings(disable=True)
    args = ['python3', 'deploy/kubernetes/dev.py', 'deploy', '--name', name]
    deps = ['backend', 'frontend', 'deploy/clamav', 'deploy/kubernetes', 'deploy/Caddyfile', 'deploy/garage.toml', 'deploy/.env.schema']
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
else:
    args = ['--federation'] if options.get('federation', False) else []
    tool = './.kaede-tools/bin/kaedectl'
    cnpg = options.get('cnpg', False)
    if cnpg:
        args += ['--cnpg']
        k8s_kind('Cluster', api_version='postgresql.cnpg.io/v1', pod_readiness='wait')
    if options.get('env-file', ''):
        args += ['--env-file', options['env-file']]

    watch_file('deploy/kubernetes')
    watch_file('deploy/Caddyfile')
    watch_file('deploy/internal/render')
    watch_file('deploy/internal/development')
    watch_file('deploy/observability')
    watch_file('deploy/.env.schema')
    if options.get('federation', False):
        watch_file('deploy/.env.alpha')
        watch_file('deploy/.env.beta')
    local(['make', 'kaedectl-dev'], quiet=True)
    watch_file(options.get('env-file', '.env'))

    metadata = decode_json(local([tool, 'dev', 'metadata'] + args, quiet=True))
    if k8s_context() != metadata['context']:
        fail('Wrong Kubernetes context. Start this checkout using make dev or make dev-federation.')
    allow_k8s_contexts(metadata['context'])
    analytics_settings(False)
    disable_snapshots()
    # This pruner only handles host Docker, not the dev node's containerd images.
    # Keep the shared daemon untouched; use make dev-prune with Tilt idle.
    docker_prune_settings(disable=True)
    update_settings(max_parallel_updates=1)

    custom_build('kaede-backend', [tool, 'dev', 'build-image', '--service=backend'] + args, deps=['backend'], ignore=['backend/.venv', 'backend/.ruff_cache', 'backend/.pytest_cache', 'backend/.mypy_cache', 'backend/**/__pycache__'], disable_push=True, skips_local_docker=True, live_update=[
        fall_back_on(['backend/pyproject.toml', 'backend/uv.lock', 'backend/Dockerfile', 'backend/migrations']),
        sync('backend/app', '/workspace/app'),
        sync('backend/scripts', '/workspace/scripts'),
    ])
    custom_build('kaede-frontend', [tool, 'dev', 'build-image', '--service=frontend'] + args, deps=['frontend'], ignore=['frontend/node_modules', 'frontend/.svelte-kit', 'frontend/build'], disable_push=True, skips_local_docker=True, live_update=[
        fall_back_on(['frontend/package.json', 'frontend/pnpm-lock.yaml', 'frontend/Dockerfile', 'frontend/patches']),
        sync('frontend/src', '/workspace/src'),
        sync('frontend/static', '/workspace/static'),
    ])


    workload_to_resource_function(resource_name)
    render_args = args
    if options.get('retain-postgres', ''):
        render_args = args + ['--retain-postgres=' + options['retain-postgres']]
    rendered = local([tool, 'dev', 'render'] + render_args, quiet=True)
    if 'kaede-clamav:development' in str(rendered):
        custom_build('kaede-clamav', [tool, 'dev', 'build-image', '--service=clamav'] + args, deps=['deploy/clamav'], disable_push=True, skips_local_docker=True)
    k8s_yaml(rendered)
    database = 'kaede-pg-' if cnpg else 'postgres-'
    for ns in metadata['namespaces']:
        k8s_resource('preflight-' + ns)
        k8s_resource('migrate-' + ns, resource_deps=['preflight-' + ns, database + ns, 'dragonfly-' + ns])
        k8s_resource('storage-init-' + ns, resource_deps=['preflight-' + ns])
        for role in ['api', 'gateway', 'worker', 'scheduler']:
            k8s_resource(role + '-' + ns, resource_deps=['migrate-' + ns, 'storage-init-' + ns])
        k8s_resource('caddy-' + ns, resource_deps=['api-' + ns, 'gateway-' + ns, 'frontend-' + ns])
