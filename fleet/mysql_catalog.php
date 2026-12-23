<?php
// Only tokenized literal configuration values are read. Site PHP is never included.
ini_set('display_errors','0'); ini_set('log_errors','0');
$config=json_decode(base64_decode('__CONFIG_B64__'),true);
$queries=json_decode(base64_decode('__QUERIES_B64__'),true);
function literal($token) {
    if (!is_array($token) || $token[0]!==T_CONSTANT_ENCAPSED_STRING) return null;
    $s=substr($token[1],1,-1);
    if ($token[1][0]==="'") return str_replace(array("\\'","\\\\"),array("'","\\"),$s);
    return stripcslashes($s);
}
function tokens($path) {
    if (!is_file($path) || !is_readable($path)) return array();
    $tokens=token_get_all(file_get_contents($path)); $out=array();
    foreach($tokens as $t) if (!is_array($t) || !in_array($t[0],array(T_WHITESPACE,T_COMMENT,T_DOC_COMMENT,T_OPEN_TAG,T_CLOSE_TAG))) $out[]=$t;
    return $out;
}
function credentials($root) {
    $t=tokens($root.'/bitrix/.settings.php');$out=array();$active=false;$connections=false;
    for($i=0;$i<count($t)-2;$i++) {
        $key=literal($t[$i]);
        if($key==='connections')$connections=true;
        if($connections && $key==='default') $active=true;
        if($active && in_array($key,array('host','database','login','password')) && is_array($t[$i+1]) && $t[$i+1][0]===T_DOUBLE_ARROW) {
            $value=literal($t[$i+2]); if($value!==null && !array_key_exists($key,$out))$out[$key]=$value;
        }
    }
    if(isset($out['host'],$out['database'],$out['login'],$out['password'])) return $out;
    $t=tokens($root.'/bitrix/php_interface/dbconn.php');$map=array('DBHost'=>'host','DBName'=>'database','DBLogin'=>'login','DBPassword'=>'password');
    for($i=0;$i<count($t)-2;$i++) if(is_array($t[$i]) && $t[$i][0]===T_VARIABLE && $t[$i+1]==='=') {
        $key=substr($t[$i][1],1);$value=literal($t[$i+2]);if(isset($map[$key]) && $value!==null)$out[$map[$key]]=$value;
    }
    if(isset($out['host'],$out['database'],$out['login'],$out['password']))return $out;
    $t=tokens($root.'/wp-config.php');$map=array('DB_HOST'=>'host','DB_NAME'=>'database','DB_USER'=>'login','DB_PASSWORD'=>'password');
    for($i=0;$i<count($t)-3;$i++) if(is_array($t[$i]) && $t[$i][0]===T_STRING && strtolower($t[$i][1])==='define' && $t[$i+1]==='(') {
        $key=literal($t[$i+2]);$value=isset($t[$i+4])?literal($t[$i+4]):null;
        if(isset($map[$key]) && $value!==null)$out[$map[$key]]=$value;
    }
    return $out;
}
function group_rows($rows,$kind) {
    $result=array();
    foreach($rows as $r) {
        $key=$r['schema']."\0".$r['table']."\0".$r['name'];
        if(!isset($result[$key])) {
            $n=array('schema'=>$r['schema'],'table'=>$r['table'],'name'=>$r['name'],'columns'=>array());
            if($kind==='constraints')$n+=array('type'=>$r['type'],'target_schema'=>$r['target_schema'],'target_table'=>$r['target_table'],'target_columns'=>array());
            else $n+=array('unique'=>(bool)$r['unique'],'primary'=>(bool)$r['primary'],'has_expression'=>false,'has_predicate'=>false);
            $result[$key]=$n;
        }
        if($r['column']!==null)$result[$key]['columns'][]=$r['column'];
        elseif($kind==='indexes')$result[$key]['has_expression']=true;
        if($kind==='constraints' && $r['target_column']!==null)$result[$key]['target_columns'][]=$r['target_column'];
    }
    return array_values($result);
}
$phase='credentials';
try {
    $c=credentials($config['root']);
    if(!isset($c['host'],$c['database'],$c['login'],$c['password']))throw new Exception('credentials_unavailable');
    $host=$c['host'];$extra='';
    if(preg_match('/^([^:]+):(\d+)$/',$host,$m)){$host=$m[1];$extra=';port='.$m[2];}
    elseif(preg_match('/^localhost:(\/.*)$/',$host,$m)){$extra=';unix_socket='.$m[1];$host='localhost';}
    $phase='connect';$pdo=new PDO('mysql:host='.$host.';dbname='.$c['database'].$extra.';charset=utf8mb4',$c['login'],$c['password'],array(PDO::ATTR_ERRMODE=>PDO::ERRMODE_EXCEPTION,PDO::ATTR_TIMEOUT=>8));
    $phase='readonly';$pdo->exec('SET SESSION TRANSACTION READ ONLY');$pdo->beginTransaction();
    $result=array('format'=>1,'engine'=>'MySQL');
    foreach($queries as $key=>$query){$phase=$key;$result[$key]=$pdo->query($query)->fetchAll(PDO::FETCH_ASSOC);}
    $pdo->commit();
    foreach($result['columns'] as &$column)$column['nullable']=(bool)$column['nullable'];unset($column);
    $result['constraints']=group_rows($result['constraints'],'constraints');$result['indexes']=group_rows($result['indexes'],'indexes');
    foreach($result['routines'] as &$routine){$routine['arguments']='';$routine['returns']=$routine['returns_type'];unset($routine['returns_type']);}unset($routine);
    $flags=JSON_UNESCAPED_UNICODE;if(defined('JSON_INVALID_UTF8_SUBSTITUTE'))$flags|=constant('JSON_INVALID_UTF8_SUBSTITUTE');
    $encoded=json_encode($result,$flags);if($encoded===false)throw new Exception('encoding_failed');echo $encoded;
} catch(Exception $e) { fwrite(STDERR,'schema_error:'.json_encode(array('phase'=>$phase,'code'=>(string)$e->getCode()))."\n");exit(2); }
