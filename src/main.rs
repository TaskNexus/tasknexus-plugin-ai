use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::Arc;

use axum::ServiceExt;
use sqlx::postgres::PgPoolOptions;
use tasknexus_plugin_ai::cleanup::ensure_fk_on_delete_policies;
use tasknexus_plugin_ai::{AiPluginState, build_service};
use tracing::info;

fn resolve_worker_threads() -> usize {
    std::env::var("TOKIO_WORKER_THREADS")
        .ok()
        .and_then(|value| value.trim().parse::<usize>().ok())
        .filter(|count| *count >= 1 && *count <= 16)
        .unwrap_or(2)
}

fn resolve_db_max_connections(default_connections: u32) -> u32 {
    std::env::var("PLUGIN_DB_MAX_CONNECTIONS")
        .ok()
        .and_then(|value| value.trim().parse::<u32>().ok())
        .filter(|count| *count >= 1 && *count <= 32)
        .unwrap_or(default_connections)
}

async fn shutdown_signal() {
    let ctrl_c = async {
        let _ = tokio::signal::ctrl_c().await;
    };
    #[cfg(unix)]
    let terminate = async {
        if let Ok(mut signal) =
            tokio::signal::unix::signal(tokio::signal::unix::SignalKind::terminate())
        {
            signal.recv().await;
        }
    };
    #[cfg(not(unix))]
    let terminate = std::future::pending::<()>();
    tokio::select! {
        _ = ctrl_c => {}
        _ = terminate => {}
    }
}

fn main() -> Result<(), Box<dyn std::error::Error>> {
    let worker_threads = resolve_worker_threads();
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(worker_threads)
        .max_blocking_threads(worker_threads.saturating_mul(2).max(4))
        .enable_all()
        .build()?;
    runtime.block_on(async_main())
}

async fn async_main() -> Result<(), Box<dyn std::error::Error>> {
    tracing_subscriber::fmt().init();
    let bind_address: SocketAddr = std::env::var("PLUGIN_BIND_ADDR")
        .unwrap_or_else(|_| "127.0.0.1:18105".to_string())
        .parse()?;
    let database_url = std::env::var("TASKNEXUS_DATABASE_URL")
        .or_else(|_| std::env::var("DATABASE_URL"))
        .unwrap_or_else(|_| "postgres://tasknexus:tasknexus@127.0.0.1:5432/tasknexus".to_string());
    let host_url = std::env::var("TASKNEXUS_HOST_URL")
        .unwrap_or_else(|_| "http://127.0.0.1:8000".to_string());
    let internal_token = std::env::var("PLUGIN_INTERNAL_TOKEN").unwrap_or_default();
    let data_directory = std::env::var("PLUGIN_DATA_DIR").ok().map(PathBuf::from);
    let pool = PgPoolOptions::new()
        .max_connections(resolve_db_max_connections(6))
        .idle_timeout(std::time::Duration::from_secs(300))
        .connect(&database_url)
        .await?;
    ensure_fk_on_delete_policies(&pool).await?;
    let state = Arc::new(AiPluginState::new(
        pool,
        host_url,
        internal_token,
        data_directory,
    ));
    let service = build_service(state);
    let listener = tokio::net::TcpListener::bind(bind_address).await?;
    info!("TaskNexus AI 插件 Worker 已启动：{bind_address}");
    axum::serve(
        listener,
        ServiceExt::<axum::extract::Request>::into_make_service(service),
    )
    .with_graceful_shutdown(shutdown_signal())
    .await?;
    Ok(())
}
