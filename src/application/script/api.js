((bridge) => {
  delete globalThis.__host;
  function send(...args) {
    const reply = JSON.parse(bridge(JSON.stringify(args)));
    if (reply.error != null) throw new Error(reply.error);
    return reply.value;
  }
  const fs = {};
  for (const op of ['mounts','list','stat','exists','read','write','append','mkdir','remove','copy','move','diff'])
    fs[op] = (...args) => send(op,...args);
  fs.lines = (path,start=1,end) => {
    const lines = fs.read(path).split(/\r?\n/);
    if (lines[lines.length-1] === '') lines.pop();
    return lines.slice(start-1,end);
  };
  fs.readText = fs.read;
  fs.writeText = fs.write;
  fs.appendText = fs.append;
  fs.readLines = (path, {start, end} = {}) => fs.lines(path,start,end);
  fs.edit = (path, {old, new: replacement}) => {
    const text = fs.read(path);
    if (typeof old !== 'string' || !old || typeof replacement !== 'string' || text.indexOf(old) < 0 || text.indexOf(old) !== text.lastIndexOf(old)) throw new Error('expected one exact match');
    fs.write(path, text.replace(old, () => replacement));
  };
  fs.head = (path,n=10) => fs.lines(path,1,n);
  fs.tail = (path,n=10) => n ? fs.lines(path).slice(-n) : [];
  fs.readBytes = path => new Uint8Array(send('readBytes',path));
  fs.writeBytes = (path,data) => send('writeBytes',path,Array.from(data));
  const rg = (pattern,options={},extra={}) => send('rg',pattern,typeof options === 'string' ? {...extra,path:options} : options);
  rg.files = (options={}) => send('files',null,options);
  fs.glob = (glob,path) => rg.files({path,glob});
  const wish = {
    commands: () => send('commands'), help: name => send('help',name),
    call: async (name,args={}) => send('call',name,args),
    load: name => { wish.help(name); return args => wish.call(name,args); }
  };
  Object.assign(globalThis,{fs,rg,wish,
    assert(condition,message='assertion failed'){if (!condition) throw new Error(message)},
    console:{log(...args){send('log',...args)}}});
})(__host);
