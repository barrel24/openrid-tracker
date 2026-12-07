"""Isolated HTTP, SQLite and Mosquitto TLS smoke check. Linux only, synthetic data."""
from contextlib import contextmanager
from http.cookiejar import CookieJar
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPCookieProcessor, Request, build_opener

import paho.mqtt.client as mqtt


def available_port():
    with socket.socket() as server:
        server.bind(('127.0.0.1',0))
        return server.getsockname()[1]


def wait_for(check, process=None, timeout=20):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f'{process.args[0]} exited with code {process.returncode}')
        try:
            if check():
                return
        except (URLError, ConnectionError, TimeoutError):
            pass
        time.sleep(0.2)
    raise TimeoutError('Timed out waiting for verification condition')


@contextmanager
def process(args, env=None):
    with subprocess.Popen(args,env=env) as child:
        try:
            yield child
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()


def connect_socket(port):
    with socket.create_connection(('127.0.0.1',port),timeout=1):
        return True


def run():
    with tempfile.TemporaryDirectory(prefix='openrid-ci-') as folder:
        root=Path(folder)
        key,cert=root/'key.pem',root/'cert.pem'
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-nodes','-days','1',
                        '-subj','/CN=localhost','-addext','subjectAltName=IP:127.0.0.1,DNS:localhost',
                        '-keyout',str(key),'-out',str(cert)],check=True,stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
        password=secrets.token_urlsafe(24)
        mqtt_passwords=root/'passwords'
        subprocess.run(['mosquitto_passwd','-b','-c',str(mqtt_passwords),'openrid-ci',password],
                       check=True)
        mqtt_passwords.chmod(0o600)
        broker_port,http_port=available_port(),available_port()
        while broker_port==http_port:
            http_port=available_port()
        config=root/'mosquitto.conf'
        config.write_text(f'listener {broker_port} 127.0.0.1\nallow_anonymous false\n'
                          f'password_file {mqtt_passwords}\ncertfile {cert}\nkeyfile {key}\n',
                          encoding='utf-8')
        admin=secrets.token_urlsafe(24)
        env={**os.environ,'DRONE_DB':str(root/'test.sqlite3'),'DRONE_ENABLE_HTTP_INGEST':'1',
             'DRONE_ADMIN_PASSWORD':admin,'DRONE_SESSION_SECRET':secrets.token_hex(32),
             'DRONE_MQTT_PASSWORD':password,'DRONE_MQTT_CA_FILE':str(cert),
             'DRONE_MQTT_ALLOW_PLAINTEXT':'0','DRONE_MQTT_SHARE_POSITIONS':'0',
             'DRONE_COLLECT_OPERATOR_IDS':'0','DRONE_TIMEZONE':'UTC',
             'DRONE_SERIAL_DEVICE':str(root/'no-hardware')}
        jar=CookieJar()
        opener=build_opener(HTTPCookieProcessor(jar))
        base=f'http://127.0.0.1:{http_port}'

        def http(path, method='GET', data=None, headers=None):
            raw=None if data is None else json.dumps(data).encode()
            request=Request(base+path,data=raw,method=method,headers={
                'Content-Type':'application/json',**(headers or {})})
            with opener.open(request,timeout=3) as result:
                return json.load(result)

        events={}
        discovery=threading.Event()
        received=threading.Event()
        active_namespace=''
        watcher=mqtt.Client(mqtt.CallbackAPIVersion.VERSION2,client_id='openrid-ci-listener')
        watcher.username_pw_set('openrid-ci',password)
        watcher.tls_set(ca_certs=str(cert))

        def connected(client,_,flags,reason,properties):
            if reason==0:
                client.subscribe([(active_namespace+'/#',1),('homeassistant/sensor/+/+/config',1)])

        def message(client,_,msg):
            if not msg.payload:
                return
            payload=json.loads(msg.payload) if msg.topic.rsplit('/',1)[-1]!='availability' else None
            if msg.topic.endswith('/live_aircraft/config'):
                assert payload['state_topic']==active_namespace+'/map/live'
                discovery.set()
            if msg.topic==active_namespace+'/events/airborne':
                events['airborne']=payload
                received.set()

        watcher.on_connect=connected
        watcher.on_message=message
        with process(['mosquitto','-c',str(config)]) as broker, process([
                sys.executable,'-m','uvicorn','main:app','--host','127.0.0.1',
                '--port',str(http_port),'--no-proxy-headers'],env) as app:
            wait_for(lambda:connect_socket(broker_port),broker)
            wait_for(lambda:http('/health')['ok'],app)
            http('/api/login','POST',{'password':admin})
            token=next(item.value for item in jar if item.name=='drone_session')
            saved=http('/api/settings','PUT',{'mqtt_host':'127.0.0.1','mqtt_port':broker_port,
                                               'mqtt_user':'openrid-ci'})
            active_namespace=saved['mqtt_namespace']
            watcher.connect('127.0.0.1',broker_port)
            watcher.loop_start()
            try:
                assert discovery.wait(20), 'No Home Assistant map discovery received'
                mac='02:00:00:00:00:42'
                http('/api/ingest','POST',{'type':'basic_id','mac':mac,'uas_id':'SYNTHETIC-ONLY',
                                           'id_type':1})
                http('/api/ingest','POST',{'type':'location','mac':mac,'lat':8.5,'lon':14.5,'status':2})
                assert received.wait(20), 'No live airborne event received'
                assert events['airborne']['kind']=='airborne'
                assert not {'lat','lon','uas_id','operator_id'}.intersection(events['airborne'])
                http('/api/logout','POST',{})
                try:
                    http('/api/state',headers={'Cookie':'drone_session='+token})
                except HTTPError as exc:
                    assert exc.code==401
                else:
                    raise AssertionError('Revoked cookie was still accepted')
            finally:
                watcher.disconnect()
                watcher.loop_stop()
    print('Real HTTP, MQTT TLS discovery and synthetic airborne event, and logout revocation passed.')


if __name__=='__main__':
    run()
