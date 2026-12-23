"""Collector privacy/bounds, archive validation and previous-snapshot recovery."""
import base64,io,json,os,subprocess,sys,tarfile,tempfile,types,unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'fleet'))
import manager

class FleetChecks(unittest.TestCase):
 def test_collector_and_checksum(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp)/'site';root.mkdir();(root/'bitrix/modules/core').mkdir(parents=True);(root/'local').mkdir()
   (root/'index.php').write_text('<?php function front() {}')
   (root/'api').mkdir();(root/'api.php').write_text('<?php function api() {}');(root/'api/route.php').write_text('<?php function route() {}')
   (root/'local/auth.php').write_text('<?php function login() {}')
   (root/'local/вход.php').write_text('<?php function login_unicode() {}')
   (root/'bitrix/modules/core/core.php').write_text('<?php function unwanted() {}')
   (root/'bitrix/.settings.php').write_text("<?php return ['password'=>'PRIVATE_SECRET'];")
   (root/'.env').write_text('PRIVATE_ENV_VALUE')
   (root/'local/data.sql').write_text("INSERT INTO clients VALUES ('PRIVATE_ROW');")
   outside=Path(tmp)/'private.php';outside.write_text('PRIVATE_OUTSIDE_VALUE');(root/'local/escape.php').symlink_to(outside)
   work=Path(tmp)/'work';work.mkdir()
   with patch.object(manager.os,'chown',lambda *a:None):
    stage,manifest=manager.collect({'project':'fixture','root':str(root),'alias':'local'},work)
   self.assertEqual(manifest['files'],5);self.assertEqual({str(p.relative_to(stage)) for p in stage.rglob('*') if p.is_file()},{'index.php','api.php','api/route.php','local/auth.php','local/вход.php','.symbroute-manifest.json'})
   self.assertNotIn('PRIVATE_',''.join(p.read_text() for p in stage.rglob('*') if p.is_file()))
 def test_content_only_root_is_not_indexed(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp)/'media';root.mkdir();(root/'customer.json').write_text('{"private":"not source code"}')
   work=Path(tmp)/'work';work.mkdir()
   with self.assertRaisesRegex(RuntimeError,'no_selected_source_files'):manager.collect({'project':'fixture','root':str(root),'alias':'local'},work)

 def test_unsafe_archive_rejected(self):
  with tempfile.TemporaryDirectory() as tmp:
   work=Path(tmp)
   def malicious(*a,**kw):
    with tarfile.open(fileobj=kw['stdout'],mode='w:gz') as archive:
     member=tarfile.TarInfo('../outside');member.size=1;archive.addfile(member,io.BytesIO(b'x'))
    return types.SimpleNamespace(returncode=0)
   with patch.object(manager.subprocess,'run',malicious):
    with self.assertRaisesRegex(RuntimeError,'unsafe_archive_member'):manager.collect({'alias':'local','root':tmp},work)
   self.assertFalse(work.parent.joinpath('outside').exists())
 def test_failed_import_restores_previous_source(self):
  with tempfile.TemporaryDirectory() as tmp:
   base=Path(tmp)/'fleet';root=Path(tmp)/'incoming';root.mkdir();(root/'new.php').write_text('<?php function newer() {}')
   home=base/'projects'/'fixture';(home/'source').mkdir(parents=True);(home/'source'/'old.php').write_text('previous source')
   p={'project':'fixture','root':str(root),'alias':'local','domains':[]}
   with patch.object(manager.os,'chown',lambda *a:None),patch.object(manager,'BASE',base),patch.object(manager,'save_state',lambda *a:None),patch.object(manager,'run_import',side_effect=RuntimeError('test_import_failure')):
    with self.assertRaisesRegex(RuntimeError,'test_import_failure'):manager.process(p,{}, {})
   self.assertEqual((home/'source'/'old.php').read_text(),'previous source');self.assertFalse((home/'source'/'new.php').exists())

 def test_local_prepare_failure_keeps_previous_source(self):
  with tempfile.TemporaryDirectory() as tmp:
   base=Path(tmp);home=base/'projects'/'fixture';(home/'source').mkdir(parents=True);(home/'source'/'old.go').write_text('previous')
   p={'project':'fixture','root':str(home/'incoming'),'alias':'local','prepare_source':[sys.executable,'-c','raise SystemExit(7)']}
   with patch.object(manager,'BASE',base),patch.object(manager,'save_state',lambda *a:None):
    with self.assertRaisesRegex(RuntimeError,'prepare_source_failed'):manager.process(p,{}, {})
   self.assertEqual((home/'source'/'old.go').read_text(),'previous')

if __name__=='__main__':unittest.main()
