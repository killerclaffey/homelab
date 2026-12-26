"""Read-only GitOps inventory. Run with --once and oc, or serve metrics in-cluster."""
import argparse
import re
import collections
import datetime
import http.server
import json
import pathlib
import ssl
import subprocess
import threading
import time
import urllib.parse
import urllib.request

SA = pathlib.Path('/var/run/secrets/kubernetes.io/serviceaccount')
ROX = pathlib.Path('/etc/central')
metrics = {}
RUN = {'inventory': 86400, 'central': 900, 'restore': 600, 'scans': 900}


def fetch(url, ca, token):
    req = urllib.request.Request(url, headers={'Authorization': 'Bearer ' + token.read_text().strip()})
    with urllib.request.urlopen(req, context=ssl.create_default_context(cafile=str(ca)), timeout=45) as r:
        return json.load(r)


def objects(path):
    def items(page):
        for obj in page['items']:
            obj.setdefault('kind',page['kind'].removesuffix('List'))
            yield obj
    if not SA.exists():
        return list(items(json.loads(subprocess.check_output(['oc', 'get', '--raw', path]))))
    result, cursor = [], ''
    while True:
        page = fetch('https://kubernetes.default.svc' + path + '?limit=200&continue=' +
                     urllib.parse.quote(cursor, safe=''), SA/'ca.crt', SA/'token')
        result.extend(items(page))
        cursor = page['metadata'].get('continue')
        if not cursor:
            return result


def inventory():
    apps = {a['metadata']['name'] for a in objects('/apis/argoproj.io/v1alpha1/namespaces/argocd/applications')}
    if not apps:
        raise RuntimeError('empty Argo CD inventory')
    accounts = objects('/api/v1/serviceaccounts')
    identities = {(x['metadata']['namespace'], x['metadata']['name']) for x in accounts}
    seen = set()
    counts = dict.fromkeys(['missing_application', 'untracked_workload', 'untracked_privileged',
                            'missing_service_account', 'missing_role'], 0)

    def report(reason, obj):
        m = obj['metadata']
        key = (reason, obj['kind'], m.get('namespace', '-'), m['name'])
        if key not in seen:
            print(*key, flush=True)
            counts[reason] += 1
            seen.add(key)

    rbac = '/apis/rbac.authorization.k8s.io/v1/'
    roles = objects(rbac+'roles') + objects(rbac+'clusterroles')
    refs = {(o['kind'], o['metadata'].get('namespace'), o['metadata']['name']) for o in roles}
    bindings = objects(rbac+'rolebindings') + objects(rbac+'clusterrolebindings')
    for b in bindings:
        ref, ns = b['roleRef'], b['metadata'].get('namespace')
        if (ref['kind'], ns if ref['kind']=='Role' else None, ref['name']) not in refs:
            report('missing_role', b)
        for sub in b.get('subjects') or []:
            if sub['kind']=='ServiceAccount' and (sub.get('namespace', ns), sub['name']) not in identities:
                report('missing_service_account', b)
    groups = [roles, bindings, accounts]
    for path in ('apps/v1/deployments', 'apps/v1/statefulsets', 'apps/v1/daemonsets', 'batch/v1/cronjobs'):
        groups.append(objects('/apis/'+path))
    for group in groups:
        for obj in group:
            m = obj['metadata']
            annotations = m.get('annotations', {})
            tracking = annotations.get('argocd.argoproj.io/tracking-id', '').split(':', 1)
            if len(tracking)==2 and tracking[0] not in apps:
                report('missing_application', obj)
            if obj['kind'] not in ('Deployment','DaemonSet','StatefulSet','CronJob'):
                continue
            spec = obj['spec']
            if obj['kind']=='CronJob':
                spec = spec['jobTemplate']['spec']
            pod = spec['template']['spec']
            ns = m['namespace']
            if (ns, pod.get('serviceAccountName') or 'default') not in identities:
                report('missing_service_account', obj)
            if len(tracking)==2 or m.get('ownerReferences') or annotations.get('meta.helm.sh/release-name'):
                continue
            if ns.startswith(('openshift-', 'kube-')) or ns=='openshift':
                continue
            report('untracked_workload', obj)
            if any(c.get('securityContext', {}).get('privileged') for c in pod['containers']+pod.get('initContainers', [])):
                report('untracked_privileged', obj)
    return {'homelab_inventory_candidates{reason="'+k+'"}': v for k,v in counts.items()}


def central():
    def get(path):
        return fetch('https://central.stackrox.svc/v1/'+path,ROX/'ca.crt',ROX/'token')
    rows = get('alerts?pagination.limit=20000')['alerts']
    if len(rows)>=20000:
        raise RuntimeError('alert result truncated')
    severity = collections.Counter(a['policy']['severity'].split('_')[0] for a in rows)
    result = {'homelab_alerts{severity="'+k+'"}': severity[k] for k in ('LOW','MEDIUM','HIGH','CRITICAL')}
    policies = {'privileged':'Privileged Container','old_image':'90-Day Image Age',
                'resources':'No CPU request or memory limit specified',
                'fixable':'Fixable Severity at least Important','latest':'Latest tag'}
    for key, name in policies.items():
        result['homelab_policy_hits{policy="'+key+'"}'] = sum(a['policy']['name']==name for a in rows)
    cves = {'Important':set(), 'Critical':set()}
    for a in rows:
        if a['policy']['name'] != policies['fixable']:
            continue
        for v in get('alerts/'+a['id'])['violations']:
            match = re.search(r'(CVE-[0-9-]+).*severity (Critical|Important)',v['message'])
            if match:
                cves[match[2]].add(match[1])
    for k,ids in cves.items():
        result['homelab_fixable_cves{severity="'+k+'"}'] = len(ids)
    return result


def scan_metrics(images, integrations, now):
    if not images or not integrations:
        raise ValueError('Empty Central inventory')
    counts = collections.Counter()
    for image in images:
        stamp = image['scanTime']
        if not stamp or not image['imageComponentCount']:
            counts['missing'] += 1
        elif now - datetime.datetime.fromisoformat(stamp).timestamp() > 86400:
            counts['stale'] += 1
        else:
            counts['fresh'] += 1
    result = {f'homelab_scan_images{{state="{key}"}}': counts[key]
              for key in ('fresh', 'missing', 'stale')}
    result['homelab_unhealthy_image_integrations'] = sum(
        item['status'] == 'UNHEALTHY' for item in integrations)
    return result


def scans():
    base = 'https://central.stackrox.svc'
    integrations = fetch(base + '/v1/integrationhealth/imageintegrations',
                         ROX/'ca.crt', ROX/'token')['integrationHealth']
    query = '{ images(query: "Cluster:homelab-cluster") { scanTime imageComponentCount } }'
    req = urllib.request.Request(base + '/api/graphql', data=json.dumps({'query': query}).encode(),
                                 headers={'Content-Type': 'application/json',
                                          'Authorization': 'Bearer ' + (ROX/'token').read_text().strip()})
    with urllib.request.urlopen(req, context=ssl.create_default_context(cafile=str(ROX/'ca.crt')),
                                timeout=45) as response:
        payload = json.load(response)
    if payload.get('errors'):
        raise RuntimeError('Central image query failed')
    return scan_metrics(payload['data']['images'], integrations, time.time())


def restore():
    rows = objects('/apis/velero.io/v1/namespaces/velero/restores')
    checks = [r for r in rows if r['metadata']['name'].startswith('paperless-check-') and
              r['spec'].get('namespaceMapping',{}).get('paperless-ngx')=='velero-restore-check']
    stamps = [datetime.datetime.fromisoformat(r['status']['completionTimestamp']).timestamp() for r in checks
              if r.get('status',{}).get('phase')=='Completed' and r['status'].get('completionTimestamp')]
    return {'homelab_last_paperless_restore_seconds': max(stamps,default=0)}


def refresh(task):
    while True:
        try:
            values = task()
            values['homelab_audit_success_seconds{task="'+task.__name__+'"}'] = int(time.time())
            metrics[task.__name__] = values
            print(task.__name__,values,flush=True)
        except Exception as exc:
            print(task.__name__,type(exc).__name__,getattr(exc,'code',''),flush=True)
            time.sleep(60)
            continue
        time.sleep(RUN[task.__name__])


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != '/metrics':
            return self.send_error(404)
        body = ''.join(f'{k} {v}\n' for row in list(metrics.values()) for k,v in row.items()).encode()
        self.send_response(200)
        self.send_header('Content-Type','text/plain; version=0.0.4')
        self.end_headers()
        self.wfile.write(body)

    def log_message(self,*args):
        pass


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--serve',action='store_true')
    parser.add_argument('--once',action='store_true')
    if parser.parse_args().serve:
        for fn in (inventory,central,restore,scans):
            threading.Thread(target=refresh,args=(fn,),daemon=True).start()
        http.server.HTTPServer(('',9095),Handler).serve_forever()
    else:
        print(inventory())
