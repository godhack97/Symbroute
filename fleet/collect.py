"""Read-only bounded source collector; compatible with Python 2.7/3 on SSH hosts.

Configuration is base64 JSON argv[1]. Writes a tar.gz stream, never source-host
files. Excludes credentials, generated files, uploads, dependency trees and CMS
cores. A failed transfer must never replace a previously published snapshot.
"""
from __future__ import print_function
import base64,hashlib,io,json,os,re,stat,sys,tarfile

EXTENSIONS=set(['.php','.js','.jsx','.ts','.tsx','.mjs','.cjs','.py','.rs','.go','.java','.kt','.cs','.c','.cc','.cpp','.h','.hpp','.rb','.vue','.svelte','.css','.scss','.html','.htm','.sql','.prisma','.graphql','.gql'])
EXCLUDED=set(['.git','.svn','.hg','node_modules','vendor','venv','.venv','__pycache__','uploads','upload','cache','cache_image','managed_cache','stack_cache','logs','log','backup','backups','backup_files','dist','build','.next','.nuxt','coverage','target','runtime','storage','sessions','tmp','temp','old','archive','archives','_conf','_db','_debug','_tmp','import_files','wp-admin','wp-includes','graphify-out'])
DENY=re.compile(r'(?i)(?:^\.env|\.min\.|(?:^|[-_.])(?:credentials?|secrets?|private[-_]?key|backup|dump|dbconn)(?:[-_.]|$)|^(?:wp-config|configuration|config)\.php$|^\.settings(?:_extra)?\.php$|\.(?:pem|key|p12|pfx|dump|bak|log|map)$)')
SECRET=re.compile(br'-----BEGIN (?:OPENSSH|RSA|EC) PRIVATE KEY|\bgh[pousr]_[A-Za-z0-9]{30,}|\bgithub_pat_[A-Za-z0-9_]{40,}|\bBearer\s+[A-Za-z0-9_.-]{24,}|\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.')
DUMP=re.compile(br'(?i)MySQL dump|PostgreSQL database dump|COPY\s+\S+.*FROM stdin|INSERT\s+INTO\s+[`"\w.]+\s*(?:\([^;]+\))?\s*VALUES\s*\(')

def selected(relative,bitrix):
    parts=relative.replace(os.sep,'/').split('/')
    if any(p in EXCLUDED or (p.startswith('.') and p!='.default') for p in parts[:-1]):return False
    if DENY.search(parts[-1]):return False
    if os.path.splitext(parts[-1])[1].lower() not in EXTENSIONS:return False
    if bitrix and parts[0]=='bitrix':
        if len(parts)<3 or parts[1] not in ('php_interface','templates','components'):return False
        if parts[1]=='components' and len(parts)>2 and parts[2] in ('bitrix','aspro'):return False
    return True

def main():
    cfg=json.loads(base64.b64decode(sys.argv[1]).decode('utf-8'));raw_root=cfg['root']
    if sys.version_info[0]<3:raw_root=raw_root.encode('utf-8')
    root=os.path.realpath(raw_root)
    if not os.path.isdir(root):raise RuntimeError('source_root_missing')
    bitrix=os.path.isdir(os.path.join(root,'bitrix'))
    count=0;total=0;rejected=0;invalid_paths=0;checksum=hashlib.sha256();fingerprints=[];seen=set()
    out=getattr(sys.stdout,'buffer',sys.stdout)
    with tarfile.open(fileobj=out,mode='w|gz',format=tarfile.PAX_FORMAT,encoding='utf-8') as tar:
        for directory,dirs,files in os.walk(root,followlinks=False):
            dirs[:]=sorted(d for d in dirs if d not in EXCLUDED and (not d.startswith('.') or d=='.default') and not os.path.islink(os.path.join(directory,d)))
            rel_dir=os.path.relpath(directory,root).replace(os.sep,'/')
            if bitrix and rel_dir=='bitrix':dirs[:]=[d for d in dirs if d in ('php_interface','templates','components')]
            if bitrix and rel_dir=='bitrix/components':dirs[:]=[d for d in dirs if d not in ('bitrix','aspro')]
            for name in sorted(files):
                path=os.path.join(directory,name);relative=os.path.relpath(path,root)
                if not selected(relative,bitrix):continue
                if os.path.islink(path) or not os.path.realpath(path).startswith(root+os.sep):continue
                flags=os.O_RDONLY|getattr(os,'O_NOFOLLOW',0)
                try:
                    fd=os.open(path,flags)
                    with os.fdopen(fd,'rb') as f:
                        st=os.fstat(f.fileno())
                        if not stat.S_ISREG(st.st_mode) or st.st_size>cfg.get('max_file_bytes',1048576):continue
                        data=f.read(cfg.get('max_file_bytes',1048576)+1)
                except (OSError,IOError):
                    raise RuntimeError('source_file_unreadable')
                if len(data)>cfg.get('max_file_bytes',1048576):continue
                if b'\x00' in data or SECRET.search(data) or (name.endswith('.sql') and DUMP.search(data)):
                    rejected+=1;continue
                try:archive_name=relative.decode('utf-8') if isinstance(relative,bytes) else relative
                except UnicodeError:invalid_paths+=1;continue
                count+=1;total+=len(data)
                if count>cfg.get('max_files',12000) or total>cfg.get('max_bytes',100*1024*1024):raise RuntimeError('source_budget_exceeded')
                relative=archive_name.replace(os.sep,'/');key=relative.encode('utf-8')
                fingerprints.append((key,hashlib.sha256(data).digest()))
                info=tarfile.TarInfo(relative);info.size=len(data);info.mode=0o600;info.mtime=int(st.st_mtime)
                tar.addfile(info,io.BytesIO(data));seen.add(relative)
        if not count:raise RuntimeError('no_selected_source_files')
        for key,digest in sorted(fingerprints):checksum.update(key+b'\0'+digest)
        manifest={'format':1,'hash_scheme':'sorted-file-digests','sha256':checksum.hexdigest(),'files':count,'bytes':total,'sensitive_files_skipped':rejected,'unsupported_paths_skipped':invalid_paths,'profile':'custom-cms-and-project-source','bitrix':bitrix}
        payload=json.dumps(manifest,sort_keys=True).encode('utf-8');info=tarfile.TarInfo('.symbroute-manifest.json');info.size=len(payload);info.mode=0o600;tar.addfile(info,io.BytesIO(payload))

if __name__=='__main__':main()
