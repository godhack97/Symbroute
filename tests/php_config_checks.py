"""Configuration is tokenized, never executed, and password values stay in the source process."""
import json,shutil,subprocess,tempfile,unittest
from pathlib import Path

@unittest.skipUnless(shutil.which('php'),'PHP CLI is optional on the development host')
class ConfigChecks(unittest.TestCase):
 def test_config_not_executed(self):
  with tempfile.TemporaryDirectory() as tmp:
   root=Path(tmp);(root/'bitrix').mkdir();marker=root/'executed'
   cfg="<?php file_put_contents("+json.dumps(str(marker))+",'bad'); return ['connections'=>['value'=>['default'=>['host'=>'localhost','database'=>'fixture','login'=>'fixture','password'=>'dummy_password']]]];"
   (root/'bitrix/.settings.php').write_text(cfg)
   script=Path(__file__).resolve().parents[1].joinpath('fleet/mysql_catalog.php').read_text().split("$phase='credentials';",1)[0]
   script+="\n$c=credentials("+json.dumps(str(root))+ "); echo json_encode(array('keys'=>array_keys($c),'valid'=>$c['password']==='dummy_password'));"
   r=subprocess.run(['php','-d','display_errors=0'],input=script,capture_output=True,text=True,check=True)
   value=json.loads(r.stdout);self.assertEqual(sorted(value['keys']),['database','host','login','password']);self.assertTrue(value['valid']);self.assertFalse(marker.exists());self.assertNotIn('dummy_password',r.stdout)

if __name__=='__main__':unittest.main()
