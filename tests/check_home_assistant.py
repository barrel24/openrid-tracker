"""End-to-end MQTT discovery in a disposable Home Assistant Container."""
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile
from urllib.parse import urlencode
from urllib.request import HTTPCookieProcessor, Request, build_opener

from check_live_mqtt import available_port, connect_socket, process, wait_for

IMAGE = 'ghcr.io/home-assistant/home-assistant:2026.12.0@sha256:c9919da0a62f34530d1c640e15c4ec145e86360e22c30d6c55fb59304824f6b6'


def request(opener, url, data=None, headers=None):
    headers=dict(headers or {})
    if isinstance(data,dict):
        data=json.dumps(data).encode()
        headers['Content-Type']='application/json'
    with opener.open(Request(url,data=data,headers=headers),timeout=10) as response:
        return response.read()


def run():
    with tempfile.TemporaryDirectory(prefix='openrid-ha-') as folder:
        root=Path(folder)
        config_dir=root/'ha'
        (config_dir/'www').mkdir(parents=True)
        shutil.copyfile('home-assistant/openrid-map.js',config_dir/'www/openrid-map.js')
        shutil.copyfile('home-assistant/dashboard.yaml',config_dir/'dashboard.yaml')
        broker_port, tracker_port, ha_port=ports()
        (config_dir/'configuration.yaml').write_text(f"""
frontend:
config:
api:
http:
  server_host: 127.0.0.1
  server_port: {ha_port}
lovelace:
  resource_mode: yaml
  resources:
    - url: /local/openrid-map.js
      type: module
  dashboards:
    openrid-test:
      mode: yaml
      filename: dashboard.yaml
      title: OpenRID test
      show_in_sidebar: true
""",encoding='utf-8')
        mqtt_password=secrets.token_urlsafe(24)
        passwd=root/'passwords'
        subprocess.run(['mosquitto_passwd','-b','-c',str(passwd),'openrid-ci',mqtt_password],check=True)
        passwd.chmod(0o600)
        broker_conf=root/'mosquitto.conf'
        broker_conf.write_text(f'listener {broker_port} 127.0.0.1\nallow_anonymous false\n'
                               f'password_file {passwd}\n',encoding='utf-8')
        admin=secrets.token_urlsafe(24)
        tracker_env={**os.environ,'DRONE_DB':str(root/'tracker.sqlite3'),'DRONE_ADMIN_PASSWORD':admin,
                     'DRONE_SESSION_SECRET':secrets.token_hex(32),'DRONE_ENABLE_HTTP_INGEST':'1',
                     'DRONE_MQTT_PASSWORD':mqtt_password,'DRONE_MQTT_ALLOW_PLAINTEXT':'1',
                     'DRONE_MQTT_SHARE_POSITIONS':'1','DRONE_COLLECT_OPERATOR_IDS':'0',
                     'DRONE_TIMEZONE':'UTC','DRONE_SERIAL_DEVICE':str(root/'no-device')}
        app_url=f'http://127.0.0.1:{tracker_port}'
        ha_url=f'http://127.0.0.1:{ha_port}'
        container='openrid-ci-'+secrets.token_hex(6)
        tracker=build_opener(HTTPCookieProcessor(CookieJar()))
        ha=build_opener()
        try:
            subprocess.run(['docker','run','--detach','--name',container,'--network','host',
                            '--volume',f'{config_dir}:/config',IMAGE],check=True)
            with process(['mosquitto','-c',str(broker_conf)]) as broker, process([
                    sys.executable,'-m','uvicorn','main:app','--host','127.0.0.1',
                    '--port',str(tracker_port)],tracker_env) as app:
                wait_for(lambda:connect_socket(broker_port),broker)
                wait_for(lambda:json.loads(request(tracker,app_url+'/health'))['ok'],app)
                wait_for(lambda:request(ha,ha_url+'/api/onboarding'),timeout=120)
                ha_token = configure_ha(ha,ha_url,broker_port,mqtt_password)
                request(tracker,app_url+'/api/login',{'password':admin})
                request_settings=Request(app_url+'/api/settings',data=json.dumps({
                    'mqtt_host':'127.0.0.1','mqtt_port':broker_port,'mqtt_user':'openrid-ci'}).encode(),
                    method='PUT',headers={'Content-Type':'application/json'})
                with tracker.open(request_settings,timeout=10) as saved:
                    assert json.load(saved)['mqtt_namespace']
                request(tracker,app_url+'/api/ingest',{'type':'location','lat':10.25,
                        'lon':20.75,'status':2,'mac':'02:00:00:00:00:24'})
                headers={'Authorization':'Bearer '+ha_token}

                def discovered():
                    states=json.loads(request(ha,ha_url+'/api/states',headers=headers))
                    return any(s['entity_id']=='sensor.drone_tracker_live_aircraft' and
                               any(a['lat']==10.25 for a in s['attributes'].get('aircraft',[])) for s in states)

                wait_for(discovered,timeout=45)
                asset=request(ha,ha_url+'/local/openrid-map.js',headers=headers)
                assert asset==Path('home-assistant/openrid-map.js').read_bytes()
        except Exception:
            subprocess.run(['docker','logs','--tail','80',container],check=False)
            raise
        finally:
            subprocess.run(['docker','rm','--force',container],stdout=subprocess.DEVNULL,check=False)
            # The image writes its temporary config as root. Return ownership
            # after it stops so the runner can remove the generated credentials.
            subprocess.run(['docker','run','--rm','--network','none',
                            '--volume',f'{config_dir}:/config','--entrypoint','chown',IMAGE,
                            '-R',f'{os.getuid()}:{os.getgid()}','/config'],check=True)
    print('Home Assistant discovered the dashboard sensor, received a synthetic live position, and served its map module.')


def ports():
    found=set()
    while len(found)<3:
        found.add(available_port())
    return tuple(sorted(found))


def configure_ha(ha,url,broker_port,password):
    client_id=url+'/'
    auth=json.loads(request(ha,url+'/api/onboarding/users',{
        'name':'OpenRID CI','username':'openrid-ci','password':secrets.token_urlsafe(24),
        'client_id':client_id,'language':'en'}))
    code=auth['auth_code']
    token=json.loads(request(ha,url+'/auth/token',urlencode({
        'grant_type':'authorization_code','code':code,'client_id':client_id}).encode(),
        {'Content-Type':'application/x-www-form-urlencoded'}))['access_token']
    headers={'Authorization':'Bearer '+token}
    flow=json.loads(request(ha,url+'/api/config/config_entries/flow',{'handler':'mqtt'},headers))
    assert flow.get('step_id')=='broker', f'Unexpected MQTT flow step: {flow.get("step_id")}'
    result=json.loads(request(ha,url+'/api/config/config_entries/flow/'+flow['flow_id'],{
        'broker':'127.0.0.1','port':broker_port,'username':'openrid-ci','password':password,
        'protocol':'5','other_settings':{'transport':'tcp','set_ca_cert':'off','set_client_cert':False}},headers))
    assert result['type']=='create_entry', f'MQTT setup failed: {result.get("errors")}'
    return token


if __name__=='__main__':
    run()
