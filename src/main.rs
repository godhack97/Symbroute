mod api;
mod engine;
use axum::{
    body::Bytes,
    extract::{DefaultBodyLimit, Request, State},
    http::{header, StatusCode},
    middleware::{self, Next},
    response::{IntoResponse, Response},
    routing::post,
    Json, Router,
};
use deadpool_postgres::{Manager, ManagerConfig, Pool, RecyclingMethod};
use engine::Engine;
use serde_json::{json, Value};
use std::{env, sync::Arc, time::Duration};
use subtle::ConstantTimeEq;
use tokio::{
    io::{AsyncBufReadExt, AsyncWriteExt, BufReader},
    sync::Mutex,
};

struct App {
    engine: Engine,
    authorization: String,
    hosts: Vec<String>,
    origins: Vec<String>,
    tools: Value,
}
async fn gate(State(app): State<Arc<App>>, req: Request, next: Next) -> Response {
    let supplied = req
        .headers()
        .get(header::AUTHORIZATION)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    if !bool::from(supplied.as_bytes().ct_eq(app.authorization.as_bytes())) {
        return (
            StatusCode::UNAUTHORIZED,
            Json(json!({"error":"Unauthorized"})),
        )
            .into_response();
    }
    let host = req
        .headers()
        .get(header::HOST)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .split(':')
        .next()
        .unwrap_or("");
    if !app.hosts.iter().any(|h| h == host) {
        return (
            StatusCode::MISDIRECTED_REQUEST,
            Json(json!({"error":"Invalid Host header"})),
        )
            .into_response();
    }
    if let Some(origin) = req.headers().get(header::ORIGIN) {
        if !app.origins.iter().any(|allowed| Some(allowed.as_str()) == origin.to_str().ok()) {
            return (
                StatusCode::FORBIDDEN,
                Json(json!({"error":"Invalid Origin header"})),
            )
                .into_response();
        }
    }
    if let Some(version) = req.headers().get("mcp-protocol-version") {
        if !["2025-03-26", "2025-06-18", "2025-11-25"].contains(&version.to_str().unwrap_or("")) {
            return (
                StatusCode::BAD_REQUEST,
                Json(json!({"error":"Unsupported MCP protocol version"})),
            )
                .into_response();
        }
    }
    next.run(req).await
}
fn error(id: Value, code: i64, message: &str) -> Value {
    json!({"jsonrpc":"2.0","id":id,"error":{"code":code,"message":message}})
}
async fn one(app: &Arc<App>, value: &Value) -> Option<Value> {
    let id = value.get("id").cloned().unwrap_or(Value::Null);
    if value["jsonrpc"] != "2.0" || !value["method"].is_string() {
        return Some(error(id, -32600, "Invalid Request"));
    }
    if value.get("id").is_none() {
        return None;
    }
    let method = value["method"].as_str().unwrap();
    let params = &value["params"];
    let result = match method {
        "initialize" => {
            if !params["protocolVersion"].is_string()
                || !params["capabilities"].is_object()
                || !params["clientInfo"]["name"].is_string()
                || !params["clientInfo"]["version"].is_string()
            {
                return Some(error(id, -32602, "Invalid initialize parameters"));
            }
            let requested = params["protocolVersion"].as_str().unwrap_or("2025-03-26");
            let version = if ["2025-03-26", "2025-06-18", "2025-11-25"].contains(&requested) {
                requested
            } else {
                "2025-03-26"
            };
            json!({"protocolVersion":version,"capabilities":{"tools":{"listChanged":false}},"serverInfo":{"name":"Symbroute","version":env!("CARGO_PKG_VERSION")},"instructions":"Read-only project structure. Search auto resolves exact symbols/paths or semantic questions. Brief files entries contain source and [node_handle,line,symbol] rows; use handles with get/neighbors/path. detail=files lists code paths only; scope=all/code/schema selects the search domain. Schema rows contain [handle,object_type,qualified_name]. Only database structure is indexed, never application rows. detail=full fetches metadata; path restricts source prefix; diverse=false retains several nodes in a file. Agent memory is outside this service. This is a trusted-operator service; check index freshness in context."})
        }
        "ping" => json!({}),
        "tools/list" => app.tools.clone(),
        "tools/call" => {
            let Some(name) = params["name"].as_str() else {
                return Some(error(id, -32602, "Tool name required"));
            };
            let args = params.get("arguments").cloned().unwrap_or(json!({}));
            match app.engine.tool(name, args).await {
                Ok(data) => {
                    json!({"content":[{"type":"text","text":serde_json::to_string(&data).unwrap()}],"isError":false})
                }
                Err(e) => json!({"content":[{"type":"text","text":e.to_string()}],"isError":true}),
            }
        }
        _ => return Some(error(id, -32601, "Method not found")),
    };
    Some(json!({"jsonrpc":"2.0","id":id,"result":result}))
}
async fn rpc(State(app): State<Arc<App>>, headers: axum::http::HeaderMap, body: Bytes) -> Response {
    let accept = headers
        .get(header::ACCEPT)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("");
    if !accept.contains("application/json") || !accept.contains("text/event-stream") {
        return (
            StatusCode::NOT_ACCEPTABLE,
            Json(json!({"error":"Accept must include application/json and text/event-stream"})),
        )
            .into_response();
    }
    if !headers
        .get(header::CONTENT_TYPE)
        .and_then(|v| v.to_str().ok())
        .unwrap_or("")
        .starts_with("application/json")
    {
        return StatusCode::UNSUPPORTED_MEDIA_TYPE.into_response();
    }
    let value: Value = match serde_json::from_slice(&body) {
        Ok(v) => v,
        Err(_) => {
            return (
                StatusCode::BAD_REQUEST,
                Json(error(Value::Null, -32700, "Parse error")),
            )
                .into_response()
        }
    };
    if let Some(batch) = value.as_array() {
        if batch.is_empty() {
            return Json(error(Value::Null, -32600, "Empty batch")).into_response();
        }
        let mut results = Vec::new();
        for request in batch {
            if let Some(r) = one(&app, request).await {
                results.push(r);
            }
        }
        if results.is_empty() {
            StatusCode::ACCEPTED.into_response()
        } else {
            Json(json!(results)).into_response()
        }
    } else if let Some(response) = one(&app, &value).await {
        Json(response).into_response()
    } else {
        StatusCode::ACCEPTED.into_response()
    }
}
async fn unsupported() -> impl IntoResponse {
    (StatusCode::METHOD_NOT_ALLOWED, [(header::ALLOW, "POST")])
}
async fn stdio_proxy(token: &str) -> anyhow::Result<()> {
    let client = reqwest::Client::builder()
        .timeout(Duration::from_secs(120))
        .build()?;
    let url = env::var("SYMBROUTE_MCP_URL").unwrap_or("http://127.0.0.1:7781/mcp".into());
    let output = Arc::new(Mutex::new(tokio::io::stdout()));
    let protocol = Arc::new(Mutex::new(String::from("2025-03-26")));
    let mut lines = BufReader::new(tokio::io::stdin()).lines();
    let mut pending = tokio::task::JoinSet::new();
    while let Some(line) = lines.next_line().await? {
        let value: Value = serde_json::from_str(&line)?;
        let c = client.clone();
        let out = output.clone();
        let token = token.to_string();
        let url = url.clone();
        let protocol = protocol.clone();
        pending.spawn(async move {
            let initializing = value["method"] == "initialize";
            let mut request = c
                .post(&url)
                .bearer_auth(token)
                .header("accept", "application/json, text/event-stream");
            if !initializing {
                request = request.header("mcp-protocol-version", protocol.lock().await.clone());
            }
            let r = request.json(&value).send().await?;
            if r.status() == StatusCode::ACCEPTED {
                return Ok::<_, anyhow::Error>(());
            }
            let r = r.error_for_status()?.json::<Value>().await?;
            if initializing {
                if let Some(version) = r["result"]["protocolVersion"].as_str() {
                    *protocol.lock().await = version.to_string();
                }
            }
            let mut bytes = serde_json::to_vec(&r)?;
            bytes.push(b'\n');
            let mut out = out.lock().await;
            out.write_all(&bytes).await?;
            out.flush().await?;
            Ok(())
        });
        while let Some(done) = pending.try_join_next() {
            done??;
        }
    }
    while let Some(done) = pending.join_next().await {
        done??;
    }
    Ok(())
}
#[tokio::main(worker_threads = 2)]
async fn main() -> anyhow::Result<()> {
    if env::args().any(|arg| arg == "--healthcheck") {
        let port = env::var("SYMBROUTE_PORT").unwrap_or("7781".into());
        let status = reqwest::Client::new().post(format!("http://127.0.0.1:{port}/mcp")).timeout(Duration::from_secs(5)).send().await?.status();
        if status != StatusCode::UNAUTHORIZED { anyhow::bail!("Unexpected health status"); }
        return Ok(());
    }
    let token =
        env::var("SYMBROUTE_API_KEY").map_err(|_| anyhow::anyhow!("SYMBROUTE_API_KEY required"))?;
    if token.len() < 32 {
        anyhow::bail!("SYMBROUTE_API_KEY must contain at least 32 characters");
    }
    if env::args().any(|arg| arg == "--stdio-proxy") {
        return stdio_proxy(&token).await;
    }
    let config = env::var("DATABASE_URL")?.parse::<tokio_postgres::Config>()?;
    let manager = Manager::from_config(
        config,
        tokio_postgres::NoTls,
        ManagerConfig {
            recycling_method: RecyclingMethod::Fast,
        },
    );
    let pool = Pool::builder(manager)
        .max_size(8)
        .runtime(deadpool_postgres::Runtime::Tokio1)
        .wait_timeout(Some(Duration::from_secs(10)))
        .build()?;
    pool.get()
        .await?
        .batch_execute(&std::fs::read_to_string(env::var("SYMBROUTE_SCHEMA_PATH").unwrap_or("/service/schema.sql".into()))?)
        .await?;
    let engine = Engine::new(pool, env::var("EMBED_URL")?);
    engine.refresh().await?;
    let projects = {
        let c = engine.pool.get().await?;
        c.query("SELECT project FROM sync_state ORDER BY updated_at DESC LIMIT 4", &[])
            .await?
            .iter()
            .map(|r| r.get::<_, String>(0))
            .collect::<Vec<_>>()
    };
    for project in projects {
        match engine.snapshot(&project).await {
            Ok(_) => {}
            Err(e) if e.to_string() == "snapshot-too-large" => {}
            Err(e) => return Err(e),
        }
    }
    let hosts = env::var("SYMBROUTE_ALLOWED_HOSTS")
        .unwrap_or("127.0.0.1,localhost,api".into())
        .split(',')
        .map(str::to_string)
        .collect();
    let app = Arc::new(App {
        engine,
        authorization: format!("Bearer {token}"),
        hosts,
        origins: env::var("SYMBROUTE_ALLOWED_ORIGINS").unwrap_or_default().split(',').map(str::trim).filter(|s| !s.is_empty()).map(str::to_string).collect(),
        tools: serde_json::from_str(include_str!("../tools.json"))?,
    });
    let background = app.clone();
    tokio::spawn(async move {
        let mut tick = tokio::time::interval(Duration::from_millis(
            env::var("SYMBROUTE_REFRESH_MS")
                .ok()
                .and_then(|v| v.parse::<u64>().ok())
                .unwrap_or(2000)
                .clamp(10, 10000),
        ));
        loop {
            tick.tick().await;
            if background.engine.refresh().await.is_err() {
                eprintln!("Symbroute index revision check failed");
            }
        }
    });
    let router = Router::new()
        .route("/mcp", post(rpc).get(unsupported).delete(unsupported))
        .layer(DefaultBodyLimit::max(128 * 1024))
        .layer(middleware::from_fn_with_state(app.clone(), gate))
        .with_state(app);
    let port = env::var("SYMBROUTE_PORT").unwrap_or("7781".into());
    let listener = tokio::net::TcpListener::bind(format!("0.0.0.0:{port}")).await?;
    eprintln!("Symbroute listening on {port}");
    axum::serve(listener, router)
        .with_graceful_shutdown(async {
            let mut term =
                tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
                    .expect("signal handler");
            tokio::select! {_=tokio::signal::ctrl_c()=>{},_=term.recv()=>{}}
        })
        .await?;
    Ok(())
}
