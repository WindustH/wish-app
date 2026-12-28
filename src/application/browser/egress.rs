//! Shell-less Chromium uses one mandatory SOCKS endpoint for the lifetime
//! of its profile. Check every TCP destination (including new tabs, redirects,
//! subresources and WebSockets), not just an operator's initial URL.
use super::super::config::{ProxyConfig, ProxyMode};
use super::{Error, Result};
use hyper::Uri;
use hyper_util::client::{
  legacy::connect::{
    HttpConnector,
    proxy::{SocksV5, Tunnel},
  },
  proxy::matcher::Matcher,
};
use std::{
  io,
  net::{IpAddr, SocketAddr},
  sync::Arc,
  time::Duration,
};
use tokio::{
  io::{AsyncReadExt, AsyncWriteExt},
  net::{TcpListener, TcpStream},
  task::JoinSet,
};
use tokio_util::task::AbortOnDropHandle;
use tower_service::Service;

pub(super) struct Gate {
  pub address: String,
  _worker: AbortOnDropHandle<()>,
}
impl Gate {
  pub async fn start(config: &ProxyConfig) -> Result<Self> {
    let routes = Arc::new(match config.mode {
      ProxyMode::Direct => Matcher::builder().build(),
      ProxyMode::Environment => Matcher::from_env(),
      ProxyMode::Manual => {
        if !config.username.is_empty() || config.url.starts_with("https:") {
          return Err(Error::invalid(
            "Restricted Chromium requires an unauthenticated HTTP or SOCKS5 proxy",
          ));
        }
        Matcher::builder().all(config.url.clone()).build()
      }
    });
    let listener =
      TcpListener::bind((std::net::Ipv4Addr::LOCALHOST, 0)).await.map_err(Error::internal)?;
    let address = format!("socks5://{}", listener.local_addr().map_err(Error::internal)?);
    let worker = tokio::spawn(async move {
      let mut sockets = JoinSet::new();
      loop {
        tokio::select! {biased;
          Some(_)=sockets.join_next(),if !sockets.is_empty()=>{},
          next=listener.accept(),if sockets.len()<256=>{
            let Ok((mut client,_))=next else{break};
            let routes=routes.clone();
            sockets.spawn(async move {
              if let Ok(Ok(mut peer))=tokio::time::timeout(Duration::from_secs(12),open(&mut client,&routes)).await{
                let _=tokio::io::copy_bidirectional(&mut client,&mut peer).await;
              }else{let _=client.write_all(&[5,2,0,1,0,0,0,0,0,0]).await;}
            });
          }
        }
      }
    });
    Ok(Self { address, _worker: AbortOnDropHandle::new(worker) })
  }
}
fn denied() -> io::Error {
  io::ErrorKind::PermissionDenied.into()
}
async fn open(client: &mut TcpStream, routes: &Matcher) -> io::Result<TcpStream> {
  // Chromium offers exactly SOCKS5/no-auth. Never accept BIND or UDP.
  let mut hello = [0; 3];
  client.read_exact(&mut hello).await?;
  if hello != [5, 1, 0] {
    return Err(denied());
  }
  client.write_all(&[5, 0]).await?;
  client.read_exact(&mut hello).await?;
  if hello != [5, 1, 0] {
    return Err(denied());
  }
  let host = match client.read_u8().await? {
    1 => IpAddr::from(std::net::Ipv4Addr::from(client.read_u32().await?)).to_string(),
    4 => std::net::Ipv6Addr::from(client.read_u128().await?).to_string(),
    3 => {
      let mut buf = vec![0; client.read_u8().await? as usize];
      client.read_exact(&mut buf).await?;
      String::from_utf8(buf).map_err(|_| denied())?
    }
    _ => return Err(denied()),
  };
  let host = host.trim_matches(['[', ']']);
  if host.is_empty() || host.contains('%') || host.as_bytes().contains(&0) {
    return Err(denied());
  }
  let port = client.read_u16().await?;
  let addresses: Vec<_> = tokio::net::lookup_host((host, port)).await?.collect();
  if addresses.is_empty() || addresses.iter().any(|a| !crate::utils::public_ip(a.ip())) {
    return Err(denied());
  }
  // Route using the original hostname, but only pass validated numeric
  // destinations to connect or to the configured hop. No second DNS lookup.
  let scheme = if port == 443 { "https" } else { "http" };
  let authority = if host.contains(':') { format!("[{host}]") } else { host.to_owned() };
  let uri: Uri = format!("{scheme}://{authority}:{port}/").parse().map_err(|_| denied())?;
  let peer = if let Some(hop) = routes.intercept(&uri) {
    if hop.raw_auth().is_some() {
      return Err(denied());
    }
    via_proxy(hop.uri(), addresses[0]).await?
  } else {
    TcpStream::connect(&addresses[..]).await?
  };
  client.write_all(&[5, 0, 0, 1, 0, 0, 0, 0, 0, 0]).await?;
  Ok(peer)
}
async fn via_proxy(hop: &Uri, address: SocketAddr) -> io::Result<TcpStream> {
  let dst: Uri = format!("http://{address}/").parse().map_err(|_| denied())?;
  let connector = HttpConnector::new();
  let wire = match hop.scheme_str() {
    Some("http") => Tunnel::new(hop.clone(), connector).call(dst).await.map_err(|_| denied())?,
    Some("socks5" | "socks5h") => {
      let authority = hop.authority().ok_or_else(denied)?;
      let proxy = format!("http://{authority}/").parse().map_err(|_| denied())?;
      SocksV5::new(proxy, connector).local_dns(true).call(dst).await.map_err(|_| denied())?
    }
    _ => return Err(denied()),
  };
  Ok(wire.into_inner())
}
