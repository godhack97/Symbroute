use crate::engine::{self, Engine};
use anyhow::{bail, Result};
use serde::Deserialize;
use serde_json::{json, Value};
use std::collections::{HashMap, HashSet, VecDeque};

fn five() -> i64 {
    5
}
fn fifty() -> i64 {
    50
}
fn six() -> i64 {
    6
}
fn yes() -> bool {
    true
}
fn auto() -> String {
    "auto".into()
}
fn all() -> String {
    "all".into()
}
fn brief() -> String {
    "brief".into()
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct SearchArgs {
    project: String,
    query: String,
    #[serde(default = "all")]
    scope: String,
    #[serde(default = "five")]
    limit: i64,
    #[serde(default = "auto")]
    mode: String,
    #[serde(default = "brief")]
    detail: String,
    #[serde(default = "yes")]
    cache: bool,
    #[serde(default)]
    path: String,
    #[serde(default = "yes")]
    diverse: bool,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ProjectList {
    #[serde(default)] query: String,
    #[serde(default = "brief")] detail: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Project {
    project: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Id {
    project: String,
    id: String,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Neighbors {
    project: String,
    id: String,
    #[serde(default = "fifty")]
    limit: i64,
}
#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PathArgs {
    project: String,
    source: String,
    target: String,
    #[serde(default = "six")]
    max_depth: i64,
}
fn project(p: &str) -> Result<()> {
    engine::validate(p, "valid", "")
}
#[derive(Clone)]
struct Edge {
    source: String,
    target: String,
    relation: String,
    attrs: Value,
}
impl Engine {
    pub async fn tool(&self, name: &str, args: Value) -> Result<Value> {
        match name {
            "symbroute_search" => {
                let a: SearchArgs = serde_json::from_value(args)?;
                if !["auto", "exact", "semantic"].contains(&a.mode.as_str()) {
                    bail!("mode must be auto, exact or semantic");
                }
                if !["brief", "full", "files"].contains(&a.detail.as_str()) {
                    bail!("detail must be brief, full or files");
                }
                if !["all", "code", "schema"].contains(&a.scope.as_str()) {
                    bail!("scope must be all, code or schema");
                }
                if a.detail == "files" && a.scope == "schema" {
                    bail!("detail=files requires code or all scope");
                }
                let scope = if a.detail == "files" { "code" } else { &a.scope };
                let data = self
                    .search(
                        &a.project,
                        &a.query,
                        a.limit.clamp(1, 30) as usize,
                        &a.mode,
                        a.cache,
                        &a.path,
                        a.diverse,
                        scope,
                    )
                    .await?;
                Ok(if a.detail == "brief" {
                    engine::brief(&data)
                } else if a.detail == "files" {
                    engine::files(&data)
                } else {
                    data
                })
            }
            "symbroute_projects" => {
                let a: ProjectList = serde_json::from_value(args)?;
                if a.query.len()>240 || !["brief","full"].contains(&a.detail.as_str()) { bail!("Use a short project query and brief/full detail"); }
                let c = self.pool.get().await?;
                let rows=c.query("WITH counts AS (SELECT project,count(*) AS items,count(embedding) AS vectors FROM items WHERE status='active' AND kind IN ('code','schema') GROUP BY project) SELECT coalesce(c.project,r.project) AS project,coalesce(c.items,0) AS items,coalesce(c.vectors,0) AS vectors,coalesce(s.details->'source',r.settings,'{}'::jsonb) AS source,coalesce(r.status,'{}'::jsonb) AS state FROM counts c FULL JOIN project_registry r ON r.project=c.project LEFT JOIN sync_state s ON s.project=coalesce(c.project,r.project) WHERE strpos(lower(coalesce(c.project,r.project)),lower($1))>0 OR EXISTS(SELECT 1 FROM jsonb_array_elements_text(coalesce(r.settings->'domains','[]'::jsonb)) d WHERE strpos(lower(d),lower($1))>0) ORDER BY project",&[&a.query]).await?;
                Ok(json!({"projects":rows.iter().map(|r| {
                    let source: Value=r.get("source"); let state: Value=r.get("state");
                    let mut row=json!({"project":r.get::<_,String>("project"),"items":r.get::<_,i64>("items"),"vectors":r.get::<_,i64>("vectors")});
                    if a.detail=="full" { row["source"]=source; row["state"]=state; }
                    else { row["state"]=json!({"status":state["status"],"schema_status":state["schema_status"]}); }
                    row
                }).collect::<Vec<_>>()}))
            }
            "symbroute_context" => {
                let a: Project = serde_json::from_value(args)?;
                project(&a.project)?;
                let c = self.pool.get().await?;
                let index=c.query_opt("SELECT project,updated_at::text AS updated_at,details FROM sync_state WHERE project=$1",&[&a.project]).await?.map(|r|json!({"project":r.get::<_,String>("project"),"updated_at":r.get::<_,String>("updated_at"),"details":r.get::<_,Value>("details")}));
                let counts=c.query("SELECT kind,count(*) AS total,count(embedding) AS vectors FROM items WHERE project=$1 AND status='active' AND kind IN ('code','schema') GROUP BY kind",&[&a.project]).await?.iter().map(|r|json!({"kind":r.get::<_,String>("kind"),"total":r.get::<_,i64>("total"),"vectors":r.get::<_,i64>("vectors")})).collect::<Vec<_>>();
                let edges: i64 = c
                    .query_one("SELECT count(*) FROM edges WHERE project=$1", &[&a.project])
                    .await?
                    .get(0);
                let hubs=c.query("WITH endpoints AS(SELECT source AS id FROM edges WHERE project=$1 UNION ALL SELECT target FROM edges WHERE project=$1) SELECT i.id,i.title,i.attrs,count(*) AS degree FROM endpoints e JOIN items i ON i.id=e.id WHERE i.project=$1 AND i.kind IN ('code','schema') AND i.status='active' GROUP BY i.id,i.title,i.attrs ORDER BY degree DESC,i.id LIMIT 12",&[&a.project]).await?.iter().map(|r|json!({"id":r.get::<_,String>("id"),"title":r.get::<_,String>("title"),"attrs":r.get::<_,Value>("attrs"),"degree":r.get::<_,i64>("degree")})).collect::<Vec<_>>();
                Ok(
                    json!({"project":a.project,"model":engine::MODEL,"dimensions":384,"index":index,"counts":counts,"edges":edges,"hubs":hubs}),
                )
            }
            "symbroute_get" => {
                let a: Id = serde_json::from_value(args)?;
                project(&a.project)?;
                let Some(id) = self.resolve(&a.project, &a.id).await? else {
                    return Ok(json!({"item":null}));
                };
                let c = self.pool.get().await?;
                let item=c.query_opt("SELECT id,kind,title,body,attrs,status,version,updated_at::text AS updated_at FROM items WHERE project=$1 AND id=$2 AND kind IN ('code','schema') AND status='active'",&[&a.project,&id]).await?.map(|r|json!({"id":r.get::<_,String>("id"),"kind":r.get::<_,String>("kind"),"title":r.get::<_,String>("title"),"body":r.get::<_,String>("body"),"attrs":r.get::<_,Value>("attrs"),"status":r.get::<_,String>("status"),"version":r.get::<_,i32>("version"),"updated_at":r.get::<_,String>("updated_at")}));
                Ok(json!({"item":item}))
            }
            "symbroute_neighbors" => {
                let a: Neighbors = serde_json::from_value(args)?;
                project(&a.project)?;
                let Some(id) = self.resolve(&a.project, &a.id).await? else {
                    return Ok(json!({"edges":[],"nodes":[]}));
                };
                let c = self.pool.get().await?;
                let edges=c.query("SELECT project,source,target,relation,attrs FROM edges WHERE project=$1 AND(source=$2 OR target=$2) ORDER BY source,target LIMIT $3",&[&a.project,&id,&a.limit.clamp(1,100)]).await?;
                let mut ids = HashSet::new();
                let edges:Vec<Value>=edges.iter().map(|r|{let s:String=r.get("source");let t:String=r.get("target");ids.insert(s.clone());ids.insert(t.clone());json!({"project":a.project,"source":s,"target":t,"relation":r.get::<_,String>("relation"),"attrs":r.get::<_,Value>("attrs")})}).collect();
                let ids: Vec<String> = ids.into_iter().collect();
                let nodes=c.query("SELECT id,title,kind,attrs FROM items WHERE project=$1 AND kind IN ('code','schema') AND status='active' AND id=ANY($2)",&[&a.project,&ids]).await?.iter().map(|r|json!({"id":r.get::<_,String>("id"),"title":r.get::<_,String>("title"),"kind":r.get::<_,String>("kind"),"attrs":r.get::<_,Value>("attrs")})).collect::<Vec<_>>();
                Ok(json!({"edges":edges,"nodes":nodes}))
            }
            "symbroute_path" => {
                let a: PathArgs = serde_json::from_value(args)?;
                project(&a.project)?;
                let Some(source) = self.resolve(&a.project, &a.source).await? else {
                    return Ok(json!({"found":false,"path":[]}));
                };
                let Some(target) = self.resolve(&a.project, &a.target).await? else {
                    return Ok(json!({"found":false,"path":[]}));
                };
                let c = self.pool.get().await?;
                if source == target {
                    let exists=c.query_opt("SELECT 1 FROM items WHERE project=$1 AND id=$2 AND kind IN ('code','schema') AND status='active'",&[&a.project,&source]).await?.is_some();
                    return Ok(
                        json!({"found":exists,"path":if exists{vec![source]}else{Vec::new()},"edges":[]}),
                    );
                }
                let rows=c.query("SELECT source,target,relation,attrs FROM edges WHERE project=$1 ORDER BY source,target,relation",&[&a.project]).await?;
                let mut adjacent: HashMap<String, Vec<Edge>> = HashMap::new();
                for r in rows {
                    let e = Edge {
                        source: r.get("source"),
                        target: r.get("target"),
                        relation: r.get("relation"),
                        attrs: r.get("attrs"),
                    };
                    adjacent
                        .entry(e.source.clone())
                        .or_default()
                        .push(e.clone());
                    adjacent.entry(e.target.clone()).or_default().push(e);
                }
                let mut visited = HashSet::from([source.clone()]);
                let mut parent: HashMap<String, (String, Edge)> = HashMap::new();
                let mut queue = VecDeque::from([(source.clone(), 0)]);
                while let Some((at, depth)) = queue.pop_front() {
                    if at == target {
                        break;
                    }
                    if depth >= a.max_depth.clamp(1, 8) {
                        continue;
                    }
                    for e in adjacent.get(&at).into_iter().flatten() {
                        let next = if e.source == at { &e.target } else { &e.source };
                        if visited.insert(next.clone()) {
                            parent.insert(next.clone(), (at.clone(), e.clone()));
                            queue.push_back((next.clone(), depth + 1));
                        }
                    }
                }
                if !parent.contains_key(&target) {
                    return Ok(json!({"found":false,"path":[]}));
                }
                let mut at = target;
                let mut path = vec![at.clone()];
                let mut edges = Vec::new();
                while at != source {
                    let (prev, e) = parent.get(&at).unwrap();
                    edges.push(
                        json!({"source":e.source,"target":e.target,"traversal_from":prev,"traversal_to":at,"relation":e.relation,"attrs":e.attrs}),
                    );
                    at = prev.clone();
                    path.push(at.clone());
                }
                path.reverse();
                edges.reverse();
                Ok(json!({"found":true,"path":path,"edges":edges}))
            }
            _ => bail!("Unknown tool: {name}"),
        }
    }
}
