#!/usr/bin/env python3
"""Offline format 25 -> 26. Build a new directory; never edit the source.

Install only with the old service stopped. Keep the source for rollback. Do not
point the new server at the staging path: link identities use the final path.
"""
import argparse
import collections
import contextlib
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import uuid
import zipfile


def require(ok, message):
    if not ok:
        raise ValueError(message)


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def sha(path):
    with path.open('rb') as f:
        return hashlib.file_digest(f, 'sha256').hexdigest()


def key(obj, old, new):
    if old in obj:
        require(new not in obj, f'conflicting keys: {old}, {new}')
        obj[new] = obj.pop(old)


def controls(tools):
    if not isinstance(tools, dict):
        return
    key(tools, 'blob', 'library')
    key(tools, 'blob_delivery', 'library_delivery')
    if isinstance(tools.get('script_permissions'), dict):
        key(tools['script_permissions'], 'blobs', 'resources')


def linked_id(path):
    return hashlib.sha256(('wish-local-file\0'+path).encode()).hexdigest()


HASH = re.compile(r'[a-f0-9]{64}')
# Only recognize complete Wish links and placeholders, not arbitrary mentions of
# the word blob. Never rewrite user code blocks or quoted historical commands.
REF = re.compile(r'wish://blob/([^/\s<>]+)/([a-f0-9]{64}|\$\{?WISH_BLOB_ID_[A-Z0-9]+\}?)(?![\w])')
CODE = re.compile(r'(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)')
ALIAS = re.compile(r'\$(\{?)WISH_BLOB_(ROOT|ID_[A-Z0-9]+)\b')


class Conversion:
    def __init__(self, old, final):
        self.old = str(old / 'blobs') + '/'
        self.new = str(final / 'resources') + '/'
        self.links = {}
        self.aliases = {}
        self.index_updates = {}
        self.stats = collections.Counter()

    def path(self, path):
        if isinstance(path, str) and path.startswith(self.old):
            return self.new + path[len(self.old):]
        return path

    def text(self, text, managed=False):
        def replace(m):
            self.stats['references'] += 1
            return 'wish://resource/' + m[1] + '/' + self.links.get(m[2], m[2]).replace('WISH_BLOB_', 'WISH_RESOURCE_')
        def links(s):
            s = REF.sub(replace, s)
            s = re.sub(r'(\]\()\$WISH_BLOB_ROOT/\$WISH_BLOB_ID_([0-9A-Z]+)',r'\1$WISH_RESOURCE_ROOT/$WISH_RESOURCE_ID_\2',s)
            return s.replace(']('+self.old, ']('+self.new)
        if not managed:
            if text.startswith(('[File $WISH_BLOB_ID_', 'Image read and stored at "', 'Image stored at "')):
                return ALIAS.sub(r'$\1WISH_RESOURCE_\2', text)
            if 'wish://blob/'  not in text and ']($WISH_BLOB_' not in text and ']('+self.old not in text:
                return text
            return ''.join(v if i%2 else links(v) for i,v in enumerate(CODE.split(text)))
        s = links(text).replace(self.old,self.new)
        s = ALIAS.sub(r'$\1WISH_RESOURCE_\2',s)
        return re.sub(r'(?<![\w-])wish blob\b','wish library',s).replace('blob / wish library','library / wish library').replace('wish://blob/', 'wish://resource/').replace('/blobs/<id>', '/resources/<id>').replace('BLOB_ID ...','RESOURCE_ID ...').replace('reference BLOB_ID','reference RESOURCE_ID')

    def walk(self, value, path=(), managed=False):
        field = path[-1] if path else ''
        if isinstance(value, list):
            return [self.walk(v,path,managed) for v in value]
        if isinstance(value, str):
            if field in ('source','resource','resource_id','id','path','source_path') and value.startswith('$WISH_BLOB_'):
                return self.text(value, True)
            if field in ('resource_id','image_resource_id','resource','id','resources','source','image_id'):
                return self.links.get(value,value)
            if field in ('source_path','linked_path','local_path','path','directory'):
                value = self.path(value)
            if field in ('text','markdown','href','url','model_text','description','wish_environment','wish_agent_instructions','source','path','id','command','input'):
                return self.text(value,managed or field in ('wish_environment','wish_agent_instructions'))
            return value
        if not isinstance(value,dict):
            return value
        if field=='metadata' and 'next_generation_instruction' in value:managed=True
        if field == 'tools':
            controls(value)
        if field in ('System','Developer'):
            meta=value.get('metadata') or {}
            managed=isinstance(meta,dict) and (meta.get('source') in ('wish_environment','wish_agent_instructions','wish_tools') or 'next_generation_instruction' in meta)
        if field=='Application' and value.get('type') in ('context_observation','image_delivery'):managed=True
        if field in ('wish_environment','wish_agent_instructions','next_generation_instruction','instruction'):
            managed=True
        if field in ('ToolUse','ToolResult','ToolStarted','call','Application','tools','next_generation_tools','Created','ConfigUpdated'):
            if value.get('name')=='blob':
                value['name']='library'
                self.stats['tool_names']+=1
            if value.get('tool_name')=='blob':
                value['tool_name']='library'
            if field in ('tools','next_generation_tools') and 'input_schema' in value:
                managed=True
        if field in ('ImageRef','MediaRef','attachments','references','result','output','content','mention','resources','images','files','image','media','artifacts') or 'ToolResult' in path or 'Application' in path:
            for old,new in [('blob_id','resource_id'),('image_blob_id','image_resource_id'),('blob','resource')]:
                if old in value and isinstance(value[old],str) and re.fullmatch(r'(?:[^/]+/)?[0-9a-f]{64}|\$WISH_BLOB_ID_[0-9A-Z]+',value[old]):
                    key(value,old,new)
                    self.stats[old]+=1
        for k,v in list(value.items()):
            if k in ('plaintext','ciphertext','signature','data_base64','raw_response','raw_request','reasoning','code'):
                continue
            if k=='arguments' and isinstance(v,dict) and field in ('ToolUse','ToolStarted','call','Application'):
                # Only Wish CLI invocations/aliases in actual command arguments.
                v=dict(v)
                for arg in ['command','path','source','id']:
                    if isinstance(v.get(arg),str) and (arg!='command' or re.match(r'^\s*wish blob(?:\s|$)',v[arg])):
                        v[arg]=self.text(v[arg], True)
            value[k]=self.walk(v,path+(k,),managed)
        return value

    def retain_references(self, data, owner):
        # An alias in an immutable code sample or a historical tool transcript
        # must still keep its bytes alive. Record the resolved IDs, not old syntax.
        if not isinstance(data,dict) or not isinstance(data.get('message'),dict):return
        kind, message = next(iter(data['message'].items()))
        if not isinstance(message,dict):return
        metadata=message.get('metadata')
        meta=metadata if isinstance(metadata,dict) else {}
        if kind=='System' and (meta.get('source') in ('wish_environment','wish_agent_instructions') or (meta.get('next_generation_instruction') or {}).get('source') in ('wish_environment','wish_agent_instructions')):return
        aliases=self.aliases.get(owner,[])
        found=set()
        def visit(v):
            if isinstance(v,str):
                for match in re.finditer(r'(?<![A-Za-z0-9_])WISH_BLOB_ID_([0-9A-Z]{1,8})(?![A-Za-z0-9_])',v):
                    i=int(match[1],36)
                    if i<len(aliases):found.add(aliases[i])
            elif isinstance(v,list):
                for e in v:visit(e)
            elif isinstance(v,dict):
                for e in v.values():visit(e)
        visit(message)
        if found:
            require(metadata is None or isinstance(metadata,dict),'non-object message metadata with resource aliases')
            require('referenced_resource_ids' not in meta,'reserved reference field')
            meta['referenced_resource_ids']=sorted(found)
            message['metadata']=meta
            self.stats['retained_references']+=len(found)
            self.index_updates[owner,data['id']]=meta

    def convert_json(self, raw, owner=None):
        if not raw:
            return raw
        data=json.loads(raw)
        before=encode(data)
        self.walk(data)
        if owner is not None:self.retain_references(data,owner)
        after=encode(data)
        if before==after:
            return raw
        return after.encode() if isinstance(raw,bytes) else after

    def engine(self, db):
        entries={i:bytes.fromhex(name.split('/')[1]).decode() for i,name in db.execute("SELECT id,name FROM wish_list_keys WHERE name LIKE 'session/%/entries'")}

        for table,pk,col in [('wish_objects','name','value'),('wish_items','list,position','value'),
                             ('wish_history_index','id','metadata'),('wish_chat_run_projection','owner,sequence','value')]:
            where=' OR '.join([f'instr({col},?)' for _ in range(2+len(self.links))])
            select=f'SELECT {pk},{col} FROM {table} WHERE {where}'
            update=f'UPDATE {table} SET {col}=? WHERE '+ ' AND '.join(k+'=?' for k in pk.split(','))
            for *keys,raw in db.execute(select,['blob','BLOB',*self.links]):
                new=self.convert_json(raw,entries.get(keys[0]) if table=='wish_items' else None)
                if new!=raw:
                    db.execute(update,[new,*keys])
                    self.stats[table]+=1
        for owner in {k[0] for k in self.index_updates}:
            history='session/'+owner.encode().hex()+'/history'
            hid=db.execute('SELECT id FROM wish_list_keys WHERE name=?',(history,)).fetchone()[0]
            for seq,raw in db.execute('SELECT position,value FROM wish_items WHERE list=? AND length(value)>0',(hid,)):
                item=json.loads(raw)['item']
                meta=self.index_updates.get((owner,item.get('Message')))
                if meta is not None:db.execute('UPDATE wish_history_index SET metadata=? WHERE list=? AND sequence=?',(encode(meta),hid,seq))
        db.execute("UPDATE wish_history_index SET tool_name='library' WHERE tool_name='blob'")

    def catalog(self, db, dest):
        for table,sql in [('archives','pending IS NOT NULL'),('session_releases','1'),('archive_restore_ops',"state='in_progress'"),('archive_consumptions','cleanup=1')]:
            if db.execute('SELECT 1 FROM sqlite_master WHERE type=\'table\' AND name=?',(table,)).fetchone():
                require(not db.execute(f'SELECT 1 FROM {table} WHERE {sql} LIMIT 1').fetchone(), 'pending archive work: '+table)
        # Released 0.3.3 databases predate deferred cleanup. Some later
        # format-25 builds already have rows, which must be rekeyed below.
        db.executescript('''CREATE TABLE IF NOT EXISTS deferred_cleanup(
              session TEXT NOT NULL, name TEXT NOT NULL, cutoff INTEGER NOT NULL,
              PRIMARY KEY(session,name)) WITHOUT ROWID;
            CREATE TRIGGER IF NOT EXISTS deferred_cleanup_remove AFTER DELETE ON sessions
              BEGIN DELETE FROM deferred_cleanup WHERE session=OLD.id; END;
            DROP TRIGGER IF EXISTS deferred_blob_remove;
            DROP INDEX IF EXISTS blobs_owner_folder;
            DROP INDEX IF EXISTS blobs_owner_order;
            ALTER TABLE blobs RENAME TO resources;
            ALTER TABLE resources RENAME COLUMN blob_id TO resource_id;
            CREATE INDEX resources_owner_order ON resources(owner_id,pinned DESC,modified_at DESC,resource_id DESC);
            CREATE INDEX resources_owner_folder ON resources(owner_id,folder_id);
            CREATE TRIGGER deferred_resource_remove AFTER DELETE ON resources
              BEGIN DELETE FROM deferred_cleanup WHERE session=OLD.owner_id AND name=OLD.resource_id; END;''')
        for owner,old,path in list(db.execute("SELECT owner_id,resource_id,source_path FROM resources WHERE kind='link'")):
            newpath=self.path(path)
            if path!=newpath:
                require(linked_id(path)==old,'link identity mismatch')
                new=linked_id(newpath)
                self.links[old]=new
                db.execute('UPDATE resources SET source_path=?,resource_id=? WHERE owner_id=? AND resource_id=?',(newpath,new,owner,old))
                db.execute('UPDATE deferred_cleanup SET name=? WHERE session=? AND name=?',(new,owner,old))
        for rowid,path in db.execute('SELECT rowid,linked_path FROM library_folders WHERE linked_path IS NOT NULL'):
            if path!=self.path(path):
                db.execute('UPDATE library_folders SET linked_path=? WHERE rowid=?',(self.path(path),rowid))
        for table,col in [('sessions','record'),('context_state','body'),('calls','record')]:
            for rowid,raw in db.execute(f"SELECT rowid,{col} FROM {table} WHERE instr({col},'blob') OR instr({col},'BLOB')"):
                new=self.convert_json(raw)
                if new!=raw:
                    db.execute(f'UPDATE {table} SET {col}=? WHERE rowid=?',(new,rowid))
                    self.stats[table]+=1
        for owner,rid,n in db.execute("SELECT owner_id,resource_id,byte_count FROM resources WHERE kind='file'"):
            require(Path(owner).name==owner and owner not in ('','.','..') and HASH.fullmatch(rid),'unsafe resource name')
            file=dest/'resources'/owner/rid
            require(file.is_file() and file.stat().st_size==n and sha(file)==rid,'stored body integrity mismatch')
            self.stats['owned_files']+=1
        self.stats['links_rekeyed']=len(self.links)

    def alias(self, raw):
        obj=json.loads(raw)
        key(obj,'blobs','resources')
        obj['resources']=[self.links.get(i,i) for i in obj['resources']]
        require(len(set(obj['resources']))==len(obj['resources']),'alias collision')
        self.stats['alias_files']+=1
        return encode(obj).encode()

    def archive(self, src, dst, catalog):
        require(src.is_file() and not src.is_symlink() and sha(src)==catalog['sha256'] and src.stat().st_size==catalog['archive_bytes'],'archive integrity mismatch')
        with zipfile.ZipFile(src) as z, zipfile.ZipFile(dst,'x') as out:
            require(len(set(z.namelist()))==len(z.namelist()),'duplicate archive entry')
            manifest=json.loads(z.read('manifest.json'))
            require(manifest['archive_id']==catalog['archive_id'] and manifest['archive_version']==1 and 22<=manifest['format_version']<=25,'unexpected archive version or id')
            manifest['format_version']=26
            for k in ('counts','bytes','included'):
                if k in manifest:key(manifest[k],'blobs','resources')
            total=storage=resources=0
            for info in z.infolist():
                name=info.filename
                if name=='manifest.json':continue
                local=re.sub('^sessions/[^/]+/','',name)
                prefix=name[:len(name)-len(local)]
                target=local
                if local.startswith('blobs/'):
                    target='resources/'+local[len('blobs/'):]
                    if target=='resources/.blobs.json':target='resources/.resources.json'
                new=prefix+target
                require(new not in out.NameToInfo, 'archive entry collision')
                entry=zipfile.ZipInfo(new,info.date_time)
                entry.compress_type=info.compress_type
                entry.external_attr=info.external_attr
                with z.open(info) as r, out.open(entry,'w',force_zip64=info.file_size>=2**31) as w:
                    if local.startswith('storage/') and local.endswith('.jsonl'):
                        for line in r:w.write(self.convert_json(line.rstrip(b'\n'))+b'\n')
                    elif local=='management.json':w.write(self.convert_json(r.read()))
                    elif local=='blobs/.env-aliases.json':w.write(self.alias(r.read()))
                    elif local=='blobs/.blobs.json':
                        x=json.loads(r.read());key(x,'blobs','resources');w.write(encode(self.walk(x)).encode())
                    elif local=='transcript.md':
                        for line in r:w.write(self.text(line.decode()).replace('](blobs/','](resources/').encode())
                    else:shutil.copyfileobj(r,w,1024*1024)
                total+=entry.file_size
                if target.startswith('storage/'):storage+=entry.file_size
                if target.startswith('resources/'):resources+=entry.file_size
            manifest['original_bytes']=total
            if 'storage' in manifest['bytes']:manifest['bytes']['storage']=storage
            if 'resources' in manifest['bytes']:manifest['bytes']['resources']=resources
            out.writestr('manifest.json',encode(manifest))
        with zipfile.ZipFile(dst) as z:require(z.testzip() is None,'archive verification failed')
        catalog.update(manifest,archive_bytes=dst.stat().st_size,sha256=sha(dst))
        catalog.pop('blobs',None)
        self.stats['archives']+=1


def copy_data(src,dst):
    for path in src.rglob('*'):
        require(not path.is_symlink() and (path.is_file() or path.is_dir()),'unsupported resource filesystem entry')
    shutil.copytree(src,dst,symlinks=True)


def copy_db(src,dst):
    with contextlib.closing(sqlite3.connect(src.as_uri()+'?mode=ro',uri=True)) as source, contextlib.closing(sqlite3.connect(dst)) as target:
        source.backup(target,pages=2048)


def run(src,config,dest,final,live=False):
    src=src.resolve();dest=dest.resolve();final=final.resolve()
    require(src not in dest.parents and dest not in src.parents and not dest.exists(),'staging directory must be new and outside source')
    require(json.loads((src/'format.json').read_text())['version']==25,'expected format 25')
    require(not (src/'resources').exists(),'ambiguous input layout')
    settings=json.loads(config.read_text())
    require(Path(settings['data_dir']).resolve()==src,'config does not match source')
    controls(settings.get('defaults',{}).get('tools'))
    settings['data_dir']=str(final)
    dest.mkdir(mode=0o700)
    change=Conversion(src,final)
    with (src/'.wish.lock').open('rb') as lock:
        if not live:fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        copy_data(src/'blobs',dest/'resources')
        (dest/'archives').mkdir()
        for name in ['management.sqlite','wish.sqlite']:copy_db(src/name,dest/name)
        with contextlib.closing(sqlite3.connect(dest/'management.sqlite')) as db, db:
            change.catalog(db,dest)
            known=set()
            for aid,data in list(db.execute('SELECT id,manifest FROM archives')):
                require(str(uuid.UUID(aid))==aid,'invalid archive key')
                known.add(aid+'.zip');catalog=json.loads(data)
                change.archive(src/'archives'/(aid+'.zip'),dest/'archives'/(aid+'.zip'),catalog)
                db.execute('UPDATE archives SET manifest=?,bytes=? WHERE id=?',(encode(catalog),catalog['archive_bytes'],aid))
            if (src/'archives').exists():require(known=={f.name for f in (src/'archives').iterdir()},'unindexed archives; recover before upgrading')
        for alias in (dest/'resources').glob('*/.env-aliases.json'):
            alias.write_bytes(change.alias(alias.read_bytes()))
            change.aliases[alias.parent.name]=json.loads(alias.read_bytes())['resources']
        with contextlib.closing(sqlite3.connect(dest/'wish.sqlite')) as db, db:change.engine(db)
        for name in ['management.sqlite','wish.sqlite']:
            with contextlib.closing(sqlite3.connect(dest/name)) as db:
                require(db.execute('pragma integrity_check').fetchall()==[('ok',)],'corrupt '+name)
                require(not db.execute('pragma foreign_key_check').fetchone(),'foreign keys: '+name)
                require(db.execute('pragma wal_checkpoint(truncate)').fetchone()[0]==0,'checkpoint failed')
        (dest/'config.json').write_text(encode(settings)+'\n');(dest/'config.json').chmod(0o600)
        (dest/'format.json').write_text('{"version":26}\n')
    print(encode(dict(change.stats)))


if __name__=='__main__':
    os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    for arg in ('src','config','dest','final'):parser.add_argument(arg,type=Path)
    parser.add_argument('--rehearse-live',action='store_true',help='Non-authoritative snapshots only; never install them')
    args=parser.parse_args()
    require(not args.rehearse_live or args.final.resolve()==args.dest.resolve(),'live rehearsal must target the temporary copy')
    run(args.src,args.config,args.dest,args.final,args.rehearse_live)
