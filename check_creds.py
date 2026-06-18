import json, sys
d = json.load(open('/mnt/c/Users/LAP14372/Desktop/AI/.greennode.json'))
cid = d.get('client_id','')
cs = d.get('client_secret','')
print('CLIENT_ID:', cid[:8]+'...' if cid else 'MISSING')
print('SECRET:', 'SET' if cs else 'MISSING')
sys.exit(0 if cid and cs else 1)
