//! Single-use worker. No application runtime or ambient filesystem/module loader.
use boa_engine::{
  Context, JsNativeError, JsResult, JsString, JsValue, NativeFunction, Source,
  builtins::promise::PromiseState, js_string, module::IdleModuleLoader,
};
use std::{
  io::{self, Write},
  rc::Rc,
};

fn sandbox() -> io::Result<()> {
  use libc::*;
  #[cfg(target_arch = "x86_64")]
  const ARCH: u32 = 0xc000003e;
  #[cfg(target_arch = "aarch64")]
  const ARCH: u32 = 0xc00000b7;
  let ins = |code, jt, jf, k| sock_filter { code, jt, jf, k };
  // Verify the ABI, then allow only basic allocator/runtime and pipe operations.
  let mut prog = vec![
    ins(0x20, 0, 0, 4),
    ins(0x15, 1, 0, ARCH),
    ins(6, 0, 0, SECCOMP_RET_KILL_PROCESS),
    ins(0x20, 0, 0, 0),
  ];
  for call in [
    SYS_read,
    SYS_write,
    SYS_close,
    SYS_mmap,
    SYS_munmap,
    SYS_mremap,
    SYS_mprotect,
    SYS_madvise,
    SYS_brk,
    SYS_clock_gettime,
    SYS_getrandom,
    SYS_futex,
    SYS_rt_sigreturn,
    SYS_rt_sigaction,
    SYS_rt_sigprocmask,
    SYS_sigaltstack,
    SYS_exit,
    SYS_exit_group,
    SYS_getpid,
    SYS_gettid,
    SYS_sched_yield,
    SYS_fstat,
  ] {
    prog.push(ins(0x15, 0, 1, call as u32));
    prog.push(ins(6, 0, 0, SECCOMP_RET_ALLOW));
  }
  prog.push(ins(6, 0, 0, SECCOMP_RET_ERRNO | EPERM as u32));
  let filter = sock_fprog { len: prog.len() as _, filter: prog.as_mut_ptr() };
  // SAFETY: the single-threaded worker owns the filter and limits for these synchronous calls.
  unsafe {
    for (resource, size) in [(RLIMIT_AS, 384 << 20), (RLIMIT_CPU, 61), (RLIMIT_CORE, 0)] {
      if setrlimit(resource, &rlimit { rlim_cur: size, rlim_max: size }) != 0 {
        return Err(io::Error::last_os_error());
      }
    }
    if prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0
      || prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &filter) != 0
    {
      return Err(io::Error::last_os_error());
    }
  }
  Ok(())
}
fn line() -> io::Result<String> {
  let mut s = String::new();
  if io::stdin().read_line(&mut s)? == 0 {
    return Err(io::ErrorKind::UnexpectedEof.into());
  }
  Ok(s)
}
fn rpc(_: &JsValue, args: &[JsValue], _: &mut Context) -> JsResult<JsValue> {
  let err = || JsNativeError::error().with_message("script bridge error");
  let s =
    args.first().and_then(|v| v.as_string()).ok_or_else(err)?.to_std_string().map_err(|_| err())?;
  if s.contains(['\n', '\r']) {
    return Err(err().into());
  }
  println!("?{s}");
  io::stdout().flush().map_err(|_| err())?;
  Ok(JsString::from(line().map_err(|_| err())?.as_str()).into())
}
fn eval(ctx: &mut Context, code: &str) -> Result<String, String> {
  let value = ctx
    .eval(Source::from_bytes(format!("(async () => {{\n{code}\n}})()").as_bytes()))
    .map_err(|e| e.to_string())?;
  let promise = value.as_promise().ok_or("not a function body")?;
  ctx.run_jobs().map_err(|e| e.to_string())?;
  match promise.state() {
    PromiseState::Pending => Err("unresolved promise".into()),
    PromiseState::Rejected(e) => {
      Err(e.to_string(ctx).map(|s| s.to_std_string_escaped()).unwrap_or_else(|_| "JS error".into()))
    }
    PromiseState::Fulfilled(v) => {
      let value = v.to_json(ctx).map_err(|e| e.to_string())?;
      serde_json::to_string(&value).map_err(|e| e.to_string())
    }
  }
}
pub(crate) fn run() -> Result<(), Box<dyn std::error::Error>> {
  let mut ctx = Context::builder().module_loader(Rc::new(IdleModuleLoader)).build()?;
  ctx.runtime_limits_mut().set_loop_iteration_limit(10_000_000);
  ctx.runtime_limits_mut().set_recursion_limit(128);
  sandbox()?;
  ctx.register_global_builtin_callable(
    js_string!("__host"),
    1,
    NativeFunction::from_fn_ptr(rpc),
  )?;
  ctx.eval(Source::from_bytes(include_str!("api.js")))?;
  let code: String = serde_json::from_str(&line()?)?;
  match eval(&mut ctx, &code) {
    Ok(v) => println!("!{v}"),
    Err(e) => println!("-{}", serde_json::to_string(&e)?),
  }
  Ok(())
}

/// The dispatcher only accepts a single boolean. Do not register __host, install
/// api.js, run async continuations or interpolate untrusted event data as code.
pub(crate) fn filters() -> Result<(), Box<dyn std::error::Error>> {
  fn evaluate(code: &str, data: &serde_json::Value) -> JsResult<bool> {
    let mut ctx = Context::builder().module_loader(Rc::new(IdleModuleLoader)).build()?;
    // Boa keeps Symbol.for keys in a process-wide registry. Filters must not
    // be able to put data there, even if they re-enter through eval/Function.
    ctx.eval(Source::from_bytes(b"delete Symbol.for; delete Symbol.keyFor;"))?;
    ctx.runtime_limits_mut().set_loop_iteration_limit(100_000);
    ctx.runtime_limits_mut().set_recursion_limit(64);
    let src = format!("(function(event){{\"use strict\";\n{code}\n}})");
    let function = ctx
      .eval(Source::from_bytes(src.as_bytes()))?
      .as_callable()
      .ok_or_else(|| JsNativeError::typ().with_message("function expected"))?;
    let event = JsValue::from_json(data, &mut ctx)?;
    function
      .call(&JsValue::undefined(), &[event], &mut ctx)?
      .as_boolean()
      .ok_or_else(|| JsNativeError::typ().with_message("boolean expected").into())
  }
  sandbox()?;
  while let Ok(s) = line() {
    let (code, data): (String, serde_json::Value) = serde_json::from_str(&s)?;
    match evaluate(&code, &data) {
      Ok(true) => println!("1"),
      Ok(false) => println!("0"),
      Err(_) => {
        println!("E");
        break;
      }
    }
    io::stdout().flush()?;
  }
  Ok(())
}
