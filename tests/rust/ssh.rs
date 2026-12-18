use super::*;
use russh::{
  client,
  keys::{
    PrivateKey, PrivateKeyWithHashAlg, PublicKeyOrCertificate, ssh_key::private::Ed25519Keypair,
  },
};
use tokio::io::AsyncWriteExt;

struct Local(PublicKey);
impl client::Handler for Local {
  type Error = russh::Error;
  async fn check_server_key(&mut self, key: &PublicKeyOrCertificate) -> Result<bool, Self::Error> {
    Ok(key.public_key() == self.0)
  }
}

// A reader that leaves a page while a large reply is still in flight can
// close a channel without ever granting another byte of receive window.
#[tokio::test]
async fn closed_forward_releases_blocked_response() {
  tokio::time::timeout(Duration::from_secs(10), async {
    let api = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let target = api.local_addr().unwrap();
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let host = PrivateKey::from(Ed25519Keypair::from_seed(&[17; 32]));
    let client_key = PrivateKey::from(Ed25519Keypair::from_seed(&[18; 32]));
    let keys = tempfile::NamedTempFile::new().unwrap();
    std::fs::write(keys.path(), client_key.public_key().to_openssh().unwrap()).unwrap();
    let endpoint = Endpoint {
      listener,
      config: Arc::new(server::Config { keys: vec![host.clone()], ..Default::default() }),
      keys: Arc::from(keys.path()),
      target,
    };
    let stop = CancellationToken::new();
    let tasks = TaskTracker::new();
    let server = tokio::spawn(endpoint.serve(stop.clone(), tasks.clone()));
    let config = client::Config { window_size: 0, ..Default::default() };
    let mut conn =
      client::connect(Arc::new(config), addr, Local(host.public_key().clone())).await.unwrap();
    assert!(
      conn
        .authenticate_publickey("wish", PrivateKeyWithHashAlg::new(Arc::new(client_key), None))
        .await
        .unwrap()
        .success()
    );
    for disconnect in [false, true] {
      let channel = conn
        .channel_open_direct_tcpip("localhost", target.port() as u32, "127.0.0.1", 0)
        .await
        .unwrap();
      let (mut socket, _) = api.accept().await.unwrap();
      socket.write_all(&[42; 16384]).await.unwrap();
      tokio::time::sleep(Duration::from_millis(50)).await;
      assert_eq!(tasks.len(), 2);
      if disconnect {
        conn.disconnect(russh::Disconnect::ByApplication, "done", "").await.unwrap();
      } else {
        channel.close().await.unwrap();
      }
      let expected = if disconnect { 0 } else { 1 };
      for _ in 0..100 {
        if tasks.len() == expected {
          break;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
      }
      assert_eq!(tasks.len(), expected, "forward retained after close (disconnect={disconnect})");
    }
    stop.cancel();
    server.await.unwrap().unwrap();
  })
  .await
  .unwrap();
}
