from __future__ import annotations
import json
import errno
import threading
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch
import final_acceptance_session as session
import final_acceptance_campaign as campaign
import r12_device_evidence as device
import r12_release_gate as gate
from test_final_acceptance_campaign import IDENT, HEAD, CERT

APK='app-arm64-v8a-normal-release.apk'
PAYLOAD=b'controlled APK bytes'
ACK='I_AUTHORIZE_READ_ONLY_DEVICE_PROBE'

class SessionTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name);self.path=self.root/'session';self.cdir=self.root/'candidate';self.cdir.mkdir()
        self.source=self.root/'incoming';self.source.mkdir()
        apks={f'app-{abi}-normal-release.apk':{'package':gate.PACKAGE,'abi':abi,'version_code':221000+i,'version_name':'2.21.0','sha256':session.digest(PAYLOAD),'bytes':len(PAYLOAD),'certificate_sha256':CERT} for abi,i in gate.ABIS.items()}
        self.candidate=dict(IDENT,schema='obtainx.r12.signed-candidate.v1',certificate_sha256=CERT,apks=apks,package_status='SIGNED_CANDIDATE_VERIFIED',SOURCE_PASS='PASS_BUILD_LANES',HOSTED_CI_PASS='PASS_EXACT_MAIN_FULL_JOBS',publication_authorized=False)
        self.write(self.cdir/'candidate.json',self.candidate)
        p=patch.object(session,'source_identity',return_value=IDENT);p.start();self.addCleanup(p.stop)
        p=patch.object(session,'verified_candidate',side_effect=lambda *args:(self.candidate,gate.digest(self.cdir/'candidate.json')));p.start();self.addCleanup(p.stop)
        session.initial(gate.ROOT,HEAD,self.cdir,CERT,self.path)
    def write(self,path,obj):
        path.write_bytes(session.encode(obj));return {'path':path.name,'sha256':gate.digest(path)}
    def open(self):return session.Session(gate.ROOT,self.path,HEAD,self.cdir,CERT).locked()
    def input(self,s,kind,rows):
        key=session.KINDS[kind][1];doc={**s.matrices[kind],key:rows,'session_id':s.genesis['session_id'],'candidate_sha256':s.genesis['candidate_sha256']}
        p=self.source/'matrix.json';self.write(p,doc);return p
    def probe(self,s,lane='physical-system'):
        profile={'android_sdk':36,'supported_abis':['arm64-v8a'],'device_writes':False}
        def adb(serial,*args):
            if args[-1] in ('ro.kernel.qemu','ro.boot.qemu'):return '0'
            if args[0]=='get-state':return 'device'
            return 'package:/data/app/~~fixture/base.apk'
        with patch.object(session.physical,'profile',return_value=profile),patch.object(session.physical,'adb',side_effect=adb),patch.object(session,'adb_hash',return_value=(session.digest(PAYLOAD),len(PAYLOAD))):
            proof=session.probe_device(s,lane,'fixture',ACK,APK)
        sha,_=s.append('device-probe',proof);return sha,proof
    def observations(self,s,kind,name,sha,proof,tag='a'):
        backend,dk,checks=device.LANE_RULES[name] if kind=='device' else ('source','physical',dict(campaign.PROVIDER_CHECKS,authentication='REFUSED',**{'rate-limit':'REFUSED'}))
        row={'status':'PASS','apk':APK,'apk_sha256':session.digest(PAYLOAD),'backend':backend,'device_kind':dk,'android_sdk':36,'abi':'arm64-v8a','reviewer':'controlled fixture','authorized_fixture':True,'device_probe_sha256':sha,'observations':{}}
        if kind=='provider':row.update(authentication='SUPPORTED',**{'rate-limit':'SUPPORTED'})
        for check,outcome in checks.items():
            prefix=f'{tag}-{name}-{check}';a=self.source/(prefix+'.log');a.write_text(prefix+' controlled receipt');attachment={'path':a.name,'sha256':gate.digest(a),'kind':'receipt'}
            obj={**IDENT,**{k:v for k,v in row.items() if k not in ('observations','status')},'schema':'obtainx.r12.device-observation.v2' if kind=='device' else 'obtainx.final-acceptance.provider-observation.v1','certificate_sha256':CERT,'session_id':s.genesis['session_id'],'check':check,'lane':name,'provider':name,'route':'PRODUCTION_SIGNED_APP','expected_outcome':outcome,'outcome':outcome,'observed_utc':session.now(),'candidate_package_state':proof['candidate_package_state'],'target_package_state':proof['candidate_package_state'],'target_before':None,'target_after':None,'owned_session_remaining':False,'advertised_sha256':'e'*64,'downloaded_sha256':'e'*64,'attachments':[attachment]}
            row['observations'][check]=self.write(self.source/(prefix+'.json'),obj)
        row['observed_utc']=session.now();return row
    def test_pending_and_duplicate_init(self):
        with self.open() as s:
            self.assertEqual(s.summary()['recorded_status_counts']['device']['PENDING_EXTERNAL'],11)
            self.assertEqual(s.summary()['recorded_status_counts']['audit']['PENDING'],139)
            self.assertFalse(s.summary()['release_qualified'])
        with self.assertRaises(gate.Refused):session.initial(gate.ROOT,HEAD,self.cdir,CERT,self.path)
    def test_device_import_resume_and_exact_retry(self):
        with self.open() as s:
            sha,proof=self.probe(s);row=self.observations(s,'device','physical-system',sha,proof)
            p=self.input(s,'device',{'physical-system':row});tip,state=s.import_matrix('device',p,self.source)
            self.assertEqual(state,'RECORDED');self.assertEqual(s.import_matrix('device',p,self.source),(tip,'ADOPTED'))
        with self.open() as s:
            self.assertEqual(s.summary()['recorded_status_counts']['device']['PASS'],1);self.assertEqual(s.tip,tip)
            self.assertEqual(s.summary()['device_acceptance'],'NOT_ESTABLISHED')
    def test_provider_probe_binding_and_invalid_rollback(self):
        with self.open() as s:
            sha,proof=self.probe(s,'live-providers');row=self.observations(s,'provider','GitHub',sha,proof)
            row['device_probe_sha256']='0'*64;p=self.input(s,'provider',{'GitHub':row})
            with self.assertRaises(gate.Refused):s.import_matrix('provider',p,self.source)
            self.assertEqual(list(s.evidence.iterdir()),[]);self.assertEqual(len(s.events),1)
            row['device_probe_sha256']=sha;p=self.input(s,'provider',{'GitHub':row});s.import_matrix('provider',p,self.source)
        with self.open() as s:self.assertEqual(s.summary()['recorded_status_counts']['provider']['PASS'],1)
    def test_audit_supersession_and_historical_attachment_tamper(self):
        item=campaign.audit_inventory()['rows'][0];key=item['id']
        with self.open() as s:
            def row(tag):
                f=self.source/(tag+'.txt');f.write_text(tag)
                return {'status':'REVIEWED_SOURCE_SUBSET','reviewer':'fixture','reason':tag,'observed_utc':session.now(),'current_reference_digests':item['current_reference_digests'],'evidence':[{'path':f.name,'sha256':gate.digest(f)}]}
            first=row('first');s.import_matrix('audit',self.input(s,'audit',{key:first}),self.source)
            second=row('second');p=self.input(s,'audit',{key:second})
            with self.assertRaises(gate.Refused):s.import_matrix('audit',p,self.source)
            s.import_matrix('audit',p,self.source,supersede='independent correction')
            with self.assertRaises(gate.Refused):s.import_matrix('audit',self.input(s,'audit',{key:session.pending('audit')}),self.source,supersede='bad regression')
        with self.open() as s:self.assertTrue((s.evidence/'first.txt').exists())
        (self.path/'evidence'/'first.txt').write_text('tampered')
        with self.assertRaises(gate.Refused):
            with self.open():pass
    def test_crash_cleanup_and_lock(self):
        with self.open() as s:
            session.publish(s.directory/'import-intent.json',session.encode({'session_id':s.genesis['session_id'],'sequence':1,'previous_sha256':s.tip,'new_evidence':[{'path':'orphan.log','sha256':session.digest(b'orphan')}]}))
            session.publish(s.evidence/'orphan.log',b'orphan');session.publish(s.events_dir/'.pending-old',b'partial')
            with self.assertRaises(gate.Refused):
                with self.open():pass
        with self.open() as s:self.assertEqual(list(s.evidence.iterdir()),[]);self.assertEqual(list(s.events_dir.iterdir()),[])
    def test_unexplained_evidence_preserved(self):
        with self.open() as s:session.publish(s.evidence/'unknown.log',b'unexplained')
        with self.assertRaises(gate.Refused):
            with self.open():pass
        self.assertEqual((self.path/'evidence'/'unknown.log').read_bytes(),b'unexplained')
    def test_candidate_drift_and_chain_corruption(self):
        with self.open() as s:self.probe(s)
        p=self.path/'events'/'000001.json';data=json.loads(p.read_text());data['previous_sha256']='0'*64;self.write(p,data)
        with self.assertRaises(gate.Refused):
            with self.open():pass
        self.write(self.cdir/'candidate.json',{'changed':True})
        with self.assertRaises(gate.Refused):
            with self.open():pass
    def test_real_read_only_adb_transfer_bounds(self):
        bin=self.root/'bin';bin.mkdir();adb=bin/'adb';adb.write_text('#!/bin/sh\n[ "$1 $3 $4" = "-s exec-out cat" ] || exit 9\nprintf %s "controlled APK bytes"\n');adb.chmod(0o700)
        with patch.dict(os.environ,{'PATH':str(bin)+':'+os.environ['PATH']}):
            self.assertEqual(session.adb_hash('fixture','/data/app/~~fixture/base.apk',len(PAYLOAD)),(session.digest(PAYLOAD),len(PAYLOAD)))
            with self.assertRaises(gate.Refused):session.adb_hash('fixture','/data/app/~~fixture/base.apk',1)
            with self.assertRaises(gate.Refused):session.adb_hash('fixture','/data/app/../base.apk',100)
        with self.open() as s,patch.object(session.physical,'profile') as profile:
            with self.assertRaises(gate.Refused):session.probe_device(s,'physical-system','fixture','wrong',APK)
            profile.assert_not_called()
    def test_strict_json_and_symlink(self):
        with self.assertRaises(gate.Refused):session.strict_json(b'{"a":1,"a":2}')
        with self.assertRaises(gate.Refused):session.strict_json(b'{"a":NaN}')
        link=self.source/'link';link.symlink_to(self.cdir/'candidate.json')
        with self.assertRaises(OSError):session.read_bytes(link)

class PublicationTests(unittest.TestCase):
    def test_no_link_collision_symlink_and_concurrent_publish(self):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            destination = root / 'evidence'
            with patch.object(session.os, 'link', None, create=True):
                session.publish(destination, b'original')
                with self.assertRaises(FileExistsError):
                    session.publish(destination, b'replacement')
                alias = root / 'alias'
                alias.symlink_to(destination)
                with self.assertRaises(FileExistsError):
                    session.publish(alias, b'replacement')
                self.assertEqual(destination.read_bytes(), b'original')
                self.assertTrue(alias.is_symlink())
                race = root / 'race'
                barrier = threading.Barrier(2)
                outcomes = []
                def publish(value):
                    barrier.wait(timeout=5)
                    try:
                        session.publish(race, value)
                        outcomes.append(('success', value))
                    except FileExistsError:
                        outcomes.append(('collision', value))
                threads = [threading.Thread(target=publish, args=(v,)) for v in (b'a', b'b')]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=10)
                    self.assertFalse(thread.is_alive())
                self.assertEqual(sorted(x[0] for x in outcomes), ['collision', 'success'])
                self.assertEqual(race.read_bytes(), next(v for status, v in outcomes if status == 'success'))
            self.assertEqual(list(root.glob('.pending-*')), [])

    def test_legacy_fallback_and_missing_primitive_refusal(self):
        # Verify optional fallback dispatch independently of host permissions.
        # Never manufacture a Python link wrapper on Android using libc.linkat.
        # The actual kernel no-replace path is exercised by the preceding test.
        temporary = Mock(spec=Path)
        destination = Mock(spec=Path)
        with patch.object(session.ctypes, 'CDLL', return_value=object()):
            with patch.object(session.os, 'link', create=True) as link:
                session.atomic_publish(temporary, destination)
                link.assert_called_once_with(temporary, destination, follow_symlinks=False)
                temporary.unlink.assert_called_once_with()
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            real_link = getattr(os, 'link', None)
            with patch.object(session.ctypes, 'CDLL', return_value=object()):
                # An actual supported hard-link wrapper is exercised when present.
                # EACCES/EPERM/EOPNOTSUPP/ENOSYS is a genuine refusal, not success.
                if callable(real_link):
                    try:
                        session.publish(root / 'legacy', b'legacy')
                    except OSError as exc:
                        self.assertIn(exc.errno, (errno.EACCES, errno.EPERM,
                                                 errno.EOPNOTSUPP, errno.ENOSYS))
                        self.assertFalse((root / 'legacy').exists())
                    else:
                        self.assertEqual((root / 'legacy').read_bytes(), b'legacy')
                # Force the observed Android permission denial on every host.
                with patch.object(session.os, 'link', create=True,
                                  side_effect=PermissionError(errno.EACCES, 'denied')):
                    with self.assertRaises(PermissionError) as error:
                        session.publish(root / 'denied', b'never published')
                    self.assertEqual(error.exception.errno, errno.EACCES)
                    self.assertFalse((root / 'denied').exists())
                with patch.object(session.os, 'link', None, create=True):
                    with self.assertRaises(gate.Refused):
                        session.publish(root / 'refused', b'never published')
                    self.assertFalse((root / 'refused').exists())
            self.assertEqual(list(root.glob('.pending-*')), [])



if __name__=='__main__':unittest.main()
