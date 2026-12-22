"""Generate local credentials without printing them or overwriting an existing file."""
import os,secrets
from pathlib import Path
password=secrets.token_urlsafe(32)
text=f'''POSTGRES_PASSWORD={password}
DATABASE_URL=postgresql://symbroute:{password}@db:5432/symbroute
SYMBROUTE_API_KEY={secrets.token_urlsafe(48)}
EMBED_URL=http://embedder:80/embed
SYMBROUTE_PROJECT=example
SYMBROUTE_SOURCE=./workspace
SYMBROUTE_ALLOWED_HOSTS=localhost,127.0.0.1,api
SYMBROUTE_ALLOWED_ORIGINS=
'''
fd=os.open('.env',os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
with os.fdopen(fd,'w') as stream:stream.write(text)
Path('workspace').mkdir(exist_ok=True)
print('Created .env with generated credentials and workspace/. Set project and source before indexing.')
