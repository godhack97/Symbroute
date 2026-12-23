use anyhow::{anyhow, bail, Result};
use deadpool_postgres::Pool;
use lru::LruCache;
use parking_lot::Mutex;
use regex::Regex;
use serde::Serialize;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    collections::{HashMap, HashSet},
    num::NonZeroUsize,
    sync::{
        atomic::{AtomicU64, Ordering},
        Arc, OnceLock,
    },
    time::{Duration, Instant},
};
use tokio::sync::Mutex as AsyncMutex;
use tokio_postgres::IsolationLevel;

pub const MODEL: &str = "intfloat/multilingual-e5-small";
const BUDGET: usize = 96 * 1024 * 1024;
fn tokens(s: &str) -> HashSet<String> {
    static CAMEL: OnceLock<Regex> = OnceLock::new();
    static WORD: OnceLock<Regex> = OnceLock::new();
    let expanded = CAMEL
        .get_or_init(|| Regex::new(r"([a-z0-9])([A-Z])").unwrap())
        .replace_all(s, "$1 $2")
        .to_lowercase();
    WORD.get_or_init(|| Regex::new(r"[^\W_]+").unwrap())
        .find_iter(&expanded)
        .map(|m| m.as_str().to_string())
        .collect()
}
fn symbol(s: &str) -> String {
    s.trim().trim_end_matches("()").to_lowercase()
}
pub fn handle(id: &str) -> String {
    let h = Sha256::digest(id.as_bytes());
    format!(
        "n:{:02x}{:02x}{:02x}{:02x}{:02x}",
        h[0], h[1], h[2], h[3], h[4]
    )
}
pub fn validate(project: &str, query: &str, path: &str) -> Result<()> {
    static SCOPE: OnceLock<Regex> = OnceLock::new();
    static SECRET: OnceLock<Regex> = OnceLock::new();
    if !SCOPE
        .get_or_init(|| Regex::new(r"^[a-zA-Z0-9][a-zA-Z0-9._/-]{0,119}$").unwrap())
        .is_match(project)
    {
        bail!("Use an explicit project slug");
    }
    if query.trim().is_empty() || query.chars().count() > 4000 {
        bail!("Query must have 1–4000 characters");
    }
    if path.chars().count() > 300 || path.split('/').any(|p| p == "..") {
        bail!("Use a project-relative source prefix");
    }
    let secret=SECRET.get_or_init(|| Regex::new(r#"(?i)-----BEGIN .*PRIVATE KEY|\bBearer\s+\S{16,}|\beyJ[A-Za-z0-9_-]{20,}\.|(?:sk-|ghp_|github_pat_)[A-Za-z0-9_-]{20,}|(?:password|passwd|secret|api[_-]?key|token)\s*[:=]\s*['\"]?[^\s'\"]{8,}"#).unwrap());
    if secret.is_match(query) {
        bail!("Possible credential detected; remove credentials before searching");
    }
    Ok(())
}
fn normalize(v: &mut [f32]) -> Result<()> {
    if v.len() != 384 || v.iter().any(|f| !f.is_finite()) {
        bail!("Invalid vector dimensions or values");
    }
    let norm = v.iter().map(|x| x * x).sum::<f32>().sqrt();
    if norm > 0.0 {
        for f in v {
            *f /= norm;
        }
    }
    Ok(())
}
#[derive(Clone, Serialize)]
pub struct Node {
    pub id: String,
    pub kind: String,
    pub title: String,
    pub body: String,
    pub attrs: Value,
    pub version: i32,
    pub handle: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub score: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub similarity: Option<f64>,
}
impl Node {
    pub fn from_row(row: &tokio_postgres::Row) -> Self {
        let id: String = row.get("id");
        Self {
            handle: handle(&id),
            id,
            kind: row.get("kind"),
            title: row.get("title"),
            body: row.get("body"),
            attrs: row.get("attrs"),
            version: row.get("version"),
            score: None,
            similarity: None,
        }
    }
    pub fn matches(&self, scope: &str, path: &str) -> bool {
        (scope == "all" || self.kind == scope) && self.source().starts_with(path)
    }
    pub fn diversity_key(&self) -> String {
        if self.kind == "schema" {
            let object = self.attrs["table"].as_str().or_else(|| self.attrs["name"].as_str()).unwrap_or(&self.id);
            format!("schema:{}:{}:{}",self.attrs["database"],self.attrs["schema"],object)
        } else if self.source().is_empty() { self.id.clone() } else { self.source().into() }
    }
    pub fn source(&self) -> &str {
        self.attrs["source_file"].as_str().unwrap_or("")
    }
}
pub struct Snapshot {
    pub revision: String,
    pub nodes: Vec<Node>,
    pub aliases: HashMap<String, String>,
    exact: HashMap<String, Vec<usize>>,
    lexical: HashMap<String, HashSet<usize>>,
    vectors: Vec<Vec<f32>>,
    pub size: usize,
}
impl Snapshot {
    pub async fn load(pool: &Pool, project: &str) -> Result<Self> {
        let mut client = pool.get().await?;
        let tx = client
            .build_transaction()
            .isolation_level(IsolationLevel::RepeatableRead)
            .read_only(true)
            .start()
            .await?;
        let revision = tx
            .query_opt(
                "SELECT updated_at::text AS revision FROM sync_state WHERE project=$1",
                &[&project],
            )
            .await?
            .map(|r| r.get::<_, String>("revision"))
            .unwrap_or("unversioned".into());
        let rows=tx.query("SELECT id,kind,title,body,attrs,version,embedding::text AS vector FROM items WHERE project=$1 AND kind IN ('code','schema') AND status='active' ORDER BY id LIMIT 30001",&[&project]).await?;
        if rows.len()
            > std::env::var("SYMBROUTE_SNAPSHOT_MAX_NODES")
                .ok()
                .and_then(|v| v.parse::<usize>().ok())
                .unwrap_or(30000)
                .clamp(1, 30000)
        {
            bail!("snapshot-too-large");
        }
        let mut nodes = Vec::new();
        let mut vectors = Vec::new();
        let mut exact: HashMap<String, Vec<usize>> = HashMap::new();
        let mut lexical: HashMap<String, HashSet<usize>> = HashMap::new();
        let mut aliases = HashMap::new();
        let mut size = 0;
        for (i, row) in rows.iter().enumerate() {
            let node = Node::from_row(row);
            let value: Option<String> = row.get("vector");
            let mut v = if let Some(value) = value {
                value
                    .trim_start_matches('[')
                    .trim_end_matches(']')
                    .split(',')
                    .map(str::parse::<f32>)
                    .collect::<std::result::Result<Vec<_>, _>>()?
            } else {
                vec![0.0; 384]
            };
            normalize(&mut v)?;
            if aliases
                .insert(node.handle.clone(), node.id.clone())
                .is_some()
            {
                bail!("Node handle collision");
            }
            exact.entry(symbol(&node.title)).or_default().push(i);
            if node.kind == "schema" {
                for key in ["name", "qualified_name"] {
                    if let Some(name) = node.attrs[key].as_str() {
                        exact.entry(symbol(name)).or_default().push(i);
                    }
                }
            }
            if !node.source().is_empty() {
                exact
                    .entry(node.source().to_lowercase())
                    .or_default()
                    .push(i);
            }
            for token in tokens(&format!("{} {} {}", node.title, node.source(), if node.kind == "schema" { &node.body } else { "" })) {
                lexical.entry(token).or_default().insert(i);
            }
            size += node.body.len() * 2 + node.source().len() * 2 + 1024 + 384 * 4;
            nodes.push(node);
            vectors.push(v);
        }
        tx.commit().await?;
        Ok(Self {
            revision,
            nodes,
            aliases,
            exact,
            lexical,
            vectors,
            size,
        })
    }
    pub fn exact(&self, query: &str, path: &str, limit: usize, scope: &str) -> Vec<Node> {
        let mut found = self.exact.get(&symbol(query)).cloned().unwrap_or_default();
        found.sort_unstable();
        found.dedup();
        found.retain(|i| self.nodes[*i].matches(scope, path));
        found.sort_by_key(|i| {
            let n = &self.nodes[*i];
            (
                n.attrs["source_location"].as_str().unwrap_or("").is_empty(),
                n.source().contains(".test."),
                n.id.clone(),
            )
        });
        found
            .into_iter()
            .take(limit)
            .map(|i| self.nodes[i].clone())
            .collect()
    }
    pub fn search(
        &self,
        query: &str,
        q: &[f32],
        path: &str,
        limit: usize,
        diverse: bool,
        scope: &str,
    ) -> Vec<Node> {
        let mut ranked: Vec<(usize, f32)> = self
            .nodes
            .iter()
            .enumerate()
            .filter(|(_, n)| n.matches(scope, path))
            .map(|(i, _)| {
                let mut a = 0.0f32;
                let mut b = 0.0f32;
                let mut c = 0.0f32;
                let mut d = 0.0f32;
                for j in (0..384).step_by(4) {
                    a += self.vectors[i][j] * q[j];
                    b += self.vectors[i][j + 1] * q[j + 1];
                    c += self.vectors[i][j + 2] * q[j + 2];
                    d += self.vectors[i][j + 3] * q[j + 3];
                }
                (i, (a + b) + (c + d))
            })
            .collect();
        ranked.sort_by(|a, b| b.1.total_cmp(&a.1).then(a.0.cmp(&b.0)));
        let mut dense_counts: HashMap<String,usize> = HashMap::new();
        ranked.retain(|(i,_)| {
            let count=dense_counts.entry(self.nodes[*i].kind.clone()).or_default();
            *count+=1;*count<=100
        });
        let sims: HashMap<usize, f32> = ranked.iter().copied().collect();
        let mut scores: HashMap<usize, f64> = ranked
            .iter()
            .enumerate()
            .map(|(r, (i, _))| (*i, 1.0 / (61 + r) as f64))
            .collect();
        let mut hits: Option<HashSet<usize>> = None;
        for term in tokens(query) {
            let matches = self.lexical.get(&term).cloned().unwrap_or_default();
            hits = Some(match hits {
                None => matches,
                Some(h) => h.intersection(&matches).copied().collect(),
            });
        }
        let mut lex: Vec<usize> = hits
            .unwrap_or_default()
            .into_iter()
            .filter(|i| self.nodes[*i].matches(scope, path))
            .collect();
        lex.sort_by_key(|i| {
            (
                symbol(&self.nodes[*i].title) != symbol(query),
                self.nodes[*i].title.chars().count(),
                self.nodes[*i].id.clone(),
            )
        });
        let mut lexical_counts: HashMap<String,usize> = HashMap::new();
        for (rank, i) in lex.into_iter().filter(|i| {
            let count=lexical_counts.entry(self.nodes[*i].kind.clone()).or_default();
            *count+=1;*count<=100
        }).enumerate() {
            *scores.entry(i).or_default() += 1.0 / (61 + rank) as f64;
        }
        let mut indexes: Vec<usize> = scores.keys().copied().collect();
        indexes.sort_by(|a, b| {
            scores[b]
                .total_cmp(&scores[a])
                .then(self.nodes[*a].id.cmp(&self.nodes[*b].id))
        });
        let mut seen = HashSet::new();
        let mut result = Vec::new();
        for i in indexes {
            let n = &self.nodes[i];
            if diverse && !seen.insert(n.diversity_key()) {
                continue;
            }
            let mut n = n.clone();
            n.score = Some((scores[&i] * 1e6).round() / 1e6);
            n.similarity = sims.get(&i).map(|s| (*s as f64 * 1e5).round() / 1e5);
            result.push(n);
        }
        select_domains(result,limit,scope)
    }
}
// Give each requested domain a share of the result budget; rank within each domain.
fn select_domains(nodes: Vec<Node>, limit: usize, scope: &str) -> Vec<Node> {
    if scope != "all" { return nodes.into_iter().take(limit).collect(); }
    let mut code = nodes.iter().filter(|n| n.kind == "code");
    let mut schema = nodes.iter().filter(|n| n.kind == "schema");
    let mut result = Vec::new();
    while result.len() < limit {
        let a = code.next();
        let b = schema.next();
        if a.is_none() && b.is_none() { break; }
        if let Some(n) = a { result.push(n.clone()); }
        if result.len() < limit { if let Some(n) = b { result.push(n.clone()); } }
    }
    result
}
pub struct Engine {
    pub pool: Pool,
    pub client: reqwest::Client,
    pub embed_url: String,
    pub started: Instant,
    checked: AtomicU64,
    max_stale_ms: u64,
    snapshots: Mutex<LruCache<String, Arc<Snapshot>>>,
    embeddings: Mutex<LruCache<String, Arc<Vec<f32>>>>,
    stripes: Vec<AsyncMutex<()>>,
    refresh: AsyncMutex<()>,
}
impl Engine {
    pub fn new(pool: Pool, embed_url: String) -> Self {
        Self {
            pool,
            client: reqwest::Client::builder()
                .timeout(Duration::from_secs(120))
                .build()
                .unwrap(),
            embed_url,
            started: Instant::now(),
            checked: AtomicU64::new(0),
            max_stale_ms: std::env::var("SYMBROUTE_MAX_STALE_MS")
                .ok()
                .and_then(|v| v.parse::<u64>().ok())
                .unwrap_or(30000)
                .clamp(100, 30000),
            snapshots: Mutex::new(LruCache::new(NonZeroUsize::new(16).unwrap())),
            embeddings: Mutex::new(LruCache::new(NonZeroUsize::new(512).unwrap())),
            stripes: (0..32).map(|_| AsyncMutex::new(())).collect(),
            refresh: AsyncMutex::new(()),
        }
    }
    async fn load(&self, project: &str) -> Result<Arc<Snapshot>> {
        let snapshot = Arc::new(Snapshot::load(&self.pool, project).await?);
        if snapshot.size > BUDGET {
            bail!("snapshot-too-large");
        }
        let mut all = self.snapshots.lock();
        all.pop(project);
        while all.iter().map(|(_, s)| s.size).sum::<usize>() + snapshot.size > BUDGET {
            if all.pop_lru().is_none() {
                break;
            }
        }
        all.put(project.to_string(), snapshot.clone());
        Ok(snapshot)
    }
    pub async fn refresh(&self) -> Result<()> {
        let _guard = self.refresh.lock().await;
        let states = {
            let client = self.pool.get().await?;
            client
                .query(
                    "SELECT project,updated_at::text AS revision FROM sync_state",
                    &[],
                )
                .await?
                .into_iter()
                .map(|r| {
                    (
                        r.get::<_, String>("project"),
                        r.get::<_, String>("revision"),
                    )
                })
                .collect::<HashMap<_, _>>()
        };
        let current: Vec<_> = self
            .snapshots
            .lock()
            .iter()
            .map(|(p, s)| (p.clone(), s.revision.clone()))
            .collect();
        for (p, rev) in current {
            if states.get(&p).map(String::as_str).unwrap_or("unversioned") != rev {
                if !states.contains_key(&p) {
                    self.snapshots.lock().pop(&p);
                    continue;
                }
                match self.load(&p).await {
                    Ok(_) => {},
                    Err(e) if e.to_string() == "snapshot-too-large" => { self.snapshots.lock().pop(&p); },
                    Err(e) => return Err(e),
                }
            }
        }
        self.checked
            .store(self.started.elapsed().as_millis() as u64, Ordering::Relaxed);
        Ok(())
    }
    pub async fn snapshot(&self, project: &str) -> Result<Arc<Snapshot>> {
        if (self.started.elapsed().as_millis() as u64)
            .saturating_sub(self.checked.load(Ordering::Relaxed))
            > self.max_stale_ms
        {
            self.refresh().await?;
        }
        let found = { self.snapshots.lock().get(project).cloned() };
        if let Some(s) = found {
            return Ok(s);
        }
        let _guard = self.refresh.lock().await;
        let found = { self.snapshots.lock().get(project).cloned() };
        if let Some(s) = found {
            return Ok(s);
        }
        self.load(project).await
    }
    pub async fn query_vector(&self, query: &str, cache: bool) -> Result<(Arc<Vec<f32>>, bool)> {
        if cache {
            let value = { self.embeddings.lock().get(query).cloned() };
            if let Some(v) = value {
                return Ok((v, true));
            }
        }
        let hash = Sha256::digest(query.as_bytes());
        let slot = u16::from_be_bytes([hash[0], hash[1]]) as usize % 32;
        let _guard = if cache {
            Some(self.stripes[slot].lock().await)
        } else {
            None
        };
        if cache {
            let value = { self.embeddings.lock().get(query).cloned() };
            if let Some(v) = value {
                return Ok((v, true));
            }
        }
        let response = self
            .client
            .post(&self.embed_url)
            .json(&json!({"inputs":[format!("query: {query}")],"truncate":true}))
            .send()
            .await
            .map_err(|_| anyhow!("Embedding service unavailable"))?;
        if !response.status().is_success() {
            bail!("Embedding service returned an error");
        }
        let mut values: Vec<Vec<f32>> = response
            .json()
            .await
            .map_err(|_| anyhow!("Invalid embedding response"))?;
        if values.len() != 1 {
            bail!("Embedding count mismatch");
        }
        let mut value = values.remove(0);
        normalize(&mut value)?;
        if value.iter().all(|v| *v == 0.0) {
            bail!("Invalid zero embedding");
        }
        let value = Arc::new(value);
        if cache {
            self.embeddings.lock().put(query.to_string(), value.clone());
        }
        Ok((value, false))
    }
    pub async fn resolve(&self, project: &str, id: &str) -> Result<Option<String>> {
        if id.starts_with("n:") {
            Ok(self.snapshot(project).await?.aliases.get(id).cloned())
        } else {
            Ok(Some(id.to_string()))
        }
    }
    pub async fn search(
        &self,
        project: &str,
        query: &str,
        limit: usize,
        mode: &str,
        cache: bool,
        path: &str,
        diverse: bool,
        scope: &str,
    ) -> Result<Value> {
        validate(project, query, path)?;
        let query = query.split_whitespace().collect::<Vec<_>>().join(" ");
        let snapshot = match self.snapshot(project).await {
            Ok(s) => s,
            Err(e) if e.to_string() == "snapshot-too-large" => {
                return self
                    .sql_search(project, &query, limit, mode, cache, path, diverse, scope)
                    .await
            }
            Err(e) => return Err(e),
        };
        let exact = if mode != "semantic" {
            snapshot.exact(&query, path, limit, scope)
        } else {
            Vec::new()
        };
        let (via, rows) = if !exact.is_empty() || mode == "exact" {
            ("exact", exact)
        } else if !snapshot.nodes.iter().any(|n| n.matches(scope, path)) {
            ("semantic", Vec::new())
        } else {
            let (v, hit) = self.query_vector(&query, cache).await?;
            (
                if hit { "cached" } else { "semantic" },
                snapshot.search(&query, &v, path, limit, diverse, scope),
            )
        };
        Ok(json!({"project":project,"degraded":false,"model":MODEL,"mode":via,"results":rows}))
    }
    async fn sql_search(
        &self,
        project: &str,
        query: &str,
        limit: usize,
        mode: &str,
        cache: bool,
        path: &str,
        diverse: bool,
        scope: &str,
    ) -> Result<Value> {
        let client = self.pool.get().await?;
        let kinds: Vec<&str> = if scope == "all" { vec!["code", "schema"] } else { vec![scope] };
        if mode != "semantic" {
            let rows=client.query("SELECT id,kind,title,body,attrs,version FROM items WHERE project=$1 AND kind=ANY($6) AND status='active' AND starts_with(coalesce(attrs->>'source_file',''),$2) AND (lower(regexp_replace(title,'\\(\\)$',''))=$3 OR lower(attrs->>'source_file')=$4 OR lower(attrs->>'name')=$3 OR lower(attrs->>'qualified_name')=$3) ORDER BY id LIMIT $5",&[&project,&path,&symbol(query),&query.to_lowercase(),&(limit as i64),&kinds]).await?;
            let nodes: Vec<_> = rows
                .iter()
                .map(|r| {
                    let mut n = Node::from_row(r);
                    n.handle = n.id.clone();
                    n
                })
                .collect();
            if !nodes.is_empty() || mode == "exact" {
                return Ok(json!({"project":project,"degraded":false,"model":MODEL,"mode":"exact","results":nodes}));
            }
        }
        let (v, hit) = self.query_vector(query, cache).await?;
        let vector = format!(
            "[{}]",
            v.iter().map(f32::to_string).collect::<Vec<_>>().join(",")
        );
        let semantic=client.query("SELECT candidate.id,candidate.similarity FROM unnest($4::text[]) AS domain(kind) CROSS JOIN LATERAL (SELECT id,1-(embedding <=> $3::text::vector) AS similarity FROM items WHERE project=$1 AND kind=domain.kind AND status='active' AND starts_with(coalesce(attrs->>'source_file',''),$2) AND embedding IS NOT NULL ORDER BY (embedding <=> $3::text::vector)+0.0,id LIMIT 100) AS candidate ORDER BY candidate.similarity DESC,candidate.id",&[&project,&path,&vector,&kinds]).await?;
        let lexical=client.query("WITH matches AS MATERIALIZED(SELECT id FROM items WHERE project=$1 AND status='active' AND kind=ANY($5) AND starts_with(coalesce(attrs->>'source_file',''),$2) AND to_tsvector('simple',title||' '||body) @@ plainto_tsquery('simple',$3) UNION SELECT id FROM items WHERE project=$1 AND status='active' AND kind=ANY($5) AND starts_with(coalesce(attrs->>'source_file',''),$2) AND title ILIKE $4) , scores AS MATERIALIZED(SELECT i.id,i.kind,ts_rank_cd(to_tsvector('simple',i.title||' '||i.body),plainto_tsquery('simple',$3)) AS score FROM items i JOIN matches m ON m.id=i.id WHERE i.project=$1), ranked AS(SELECT id,score,row_number() OVER(PARTITION BY kind ORDER BY score DESC,id) AS position FROM scores) SELECT id FROM ranked WHERE position<=100 ORDER BY score DESC,id",&[&project,&path,&query,&format!("%{query}%"),&kinds]).await?;
        let mut scores: HashMap<String, f64> = HashMap::new();
        let mut sims = HashMap::new();
        for (i, r) in semantic.iter().enumerate() {
            let id: String = r.get("id");
            scores.insert(id.clone(), 1.0 / (61 + i) as f64);
            sims.insert(id, r.get::<_, f64>("similarity"));
        }
        for (i, r) in lexical.iter().enumerate() {
            *scores.entry(r.get("id")).or_default() += 1.0 / (61 + i) as f64;
        }
        let ids: Vec<String> = scores.keys().cloned().collect();
        let mut nodes:Vec<Node>=client.query("SELECT id,kind,title,body,attrs,version FROM items WHERE project=$1 AND id=ANY($2) AND kind IN ('code','schema') AND status='active'",&[&project,&ids]).await?.iter().map(Node::from_row).collect();
        nodes.sort_by(|a, b| {
            scores[&b.id]
                .total_cmp(&scores[&a.id])
                .then(a.id.cmp(&b.id))
        });
        let mut seen = HashSet::new();
        nodes.retain(|n| {
            !diverse || seen.insert(n.diversity_key())
        });
        let mut nodes = select_domains(nodes,limit,scope);
        for n in &mut nodes {
            n.handle = n.id.clone();
            n.score = Some(scores[&n.id]);
            n.similarity = sims.get(&n.id).copied();
        }
        Ok(
            json!({"project":project,"degraded":false,"model":MODEL,"mode":if hit{"cached"}else{"semantic"},"results":nodes}),
        )
    }
}
pub fn files(data: &Value) -> Value {
    let mut paths: Vec<&str> = Vec::new();
    if let Some(rows) = data["results"].as_array() {
        for n in rows {
            if n["kind"] != "code" { continue; }
            if let Some(source) = n["attrs"]["source_file"].as_str().filter(|s| !s.is_empty()) {
                if !paths.contains(&source) {
                    paths.push(source);
                }
            }
        }
    }
    json!({"via":data["mode"],"files":paths})
}
pub fn brief(data: &Value) -> Value {
    let mut groups: Vec<(String, Vec<Value>)> = Vec::new();
    let mut schema = Vec::new();
    if let Some(rows) = data["results"].as_array() {
        for n in rows {
            if n["kind"] == "schema" {
                schema.push(json!([n["handle"].as_str().unwrap_or(n["id"].as_str().unwrap_or("")), n["attrs"]["object_type"], n["attrs"]["qualified_name"]]));
                continue;
            }
            let source = n["attrs"]["source_file"]
                .as_str()
                .filter(|s| !s.is_empty())
                .unwrap_or("[external]");
            let row = json!([
                n["handle"]
                    .as_str()
                    .unwrap_or(n["id"].as_str().unwrap_or("")),
                n["attrs"]["source_location"].as_str().unwrap_or(""),
                n["title"]
            ]);
            if let Some((_, nodes)) = groups.iter_mut().find(|(s, _)| s == source) {
                nodes.push(row);
            } else {
                groups.push((source.into(), vec![row]));
            }
        }
    }
    let mut result = json!({"via":data["mode"],"files":groups});
    if !schema.is_empty() { result["schema"] = json!(schema); }
    result
}
