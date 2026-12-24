"""Report on changed images using the protected in-cluster GitLab project."""
import json
import os
import re
import ssl
import sys
import urllib.request
from pathlib import Path

refs = set(Path('image-refs.txt').read_text().splitlines())
if os.getenv('STACKROX_IMAGE'):
    refs.add(os.environ['STACKROX_IMAGE'])
report = {}
for image in sorted(refs):
    if not re.fullmatch(r'[a-zA-Z0-9_./:@-]+', image):
        continue
    try:
        payload = {'imageName': image}
        if image.startswith('image-registry.openshift-image-registry.svc:5000/'):
            payload.update(cluster='homelab-cluster', namespace=image.split('/')[1])
        req = urllib.request.Request('https://central.stackrox.svc/v1/images/scan',
            data=json.dumps(payload).encode(), headers={'Content-Type':'application/json',
            'Authorization':'Bearer '+os.environ['ROX_API_TOKEN']})
        with urllib.request.urlopen(req, timeout=120, context=ssl.create_default_context(
                cadata=os.environ['ROX_CA_PEM'])) as r:
            data = json.load(r)
        scan = data.get('scan') or {}
        if not scan.get('scanTime') or not scan.get('components'):
            raise ValueError('no scan')
        vulns = [v for c in scan['components'] for v in c.get('vulns',[]) if v.get('fixedBy')]
        report[image] = {sev:sorted({v['cve'] for v in vulns if v['severity']==sev+'_VULNERABILITY_SEVERITY'})
                         for sev in ('CRITICAL','IMPORTANT')}
        print(image, {k:len(v) for k,v in report[image].items()})
    except Exception as e:
        report[image] = {'error':str(getattr(e,'code',type(e).__name__))}
        print(image, 'scan unavailable', report[image]['error'])
Path('stackrox-report.json').write_text(json.dumps(report,indent=2))
print(len(report), 'images checked, report only')
sys.exit(int(any('error' in v for v in report.values())))
