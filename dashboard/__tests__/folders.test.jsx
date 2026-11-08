import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { test, expect, vi, beforeEach } from 'vitest';
import '../folders.jsx';
const { FolderPanel } = globalThis;
import fs from 'node:fs';
let calls, folders, cases, runBusy;
beforeEach(() => {
  calls = []; runBusy = false;
  folders = [{ id:'f1', name:'Mixed', parent_id:null }, { id:'f2', name:'Nested', parent_id:'f1' },
             { id:'f3', name:'Archive', parent_id:null }];
  cases = [{ id:'c1', title:'Case one', app_id:'a1', application_name:'Application A', folder_id:'f1',
             steps:[{description:'Check the first system'}] }];
  vi.spyOn(window, 'confirm').mockReturnValue(true);
});
function response(status, value) { return Promise.resolve({ ok:status===200, status, json:()=>Promise.resolve(value) }); }
function request(url, opts={}) {
  const method=opts.method || 'GET', value=opts.body ? JSON.parse(opts.body) : null;
  calls.push({url,method,value});
  if (url==='/folders' && method==='GET') return response(200,{folders:[...folders]});
  if (url==='/folders' && method==='POST') {
    folders.push({id:'new',...value}); return response(200,folders[folders.length-1]);
  }
  if (method==='PUT' && url.startsWith('/test-cases/')) {
    cases[0]={...cases[0],folder_id:value.folder_id}; return response(200,cases[0]);
  }
  if (method==='PUT' && url.startsWith('/folders/')) {
    folders=folders.map(f=>f.id===url.split('/')[2]?{...f,...value}:f);
    return response(200,folders.find(f=>f.id===url.split('/')[2]));
  }
  if (method==='DELETE') { folders=folders.filter(f=>f.id!==url.split('/')[2]); return response(200,{deleted:true}); }
  if (url.endsWith('/cases')) {
    const fid=url.split('/')[2]; return response(200,{test_cases:cases.filter(c=>c.folder_id===fid)});
  }
  if (url==='/sessions') return response(200,{sessions:[{session_id:'browser-one'}]});
  if (url.endsWith('/run') && runBusy) { runBusy=false; return response(409,{detail:'in use'}); }
  if (url.endsWith('/run')) return response(200,{id:'job',status:'pending',cases:[],summary:{}});
  if (url==='/folder-runs/job') return response(200,{id:'job',status:'completed',cases:[
    {id:'c1',title:'Case one',application_name:'Application A',version:2,status:'failed',run_id:'run-one',reason:'Assertion failed'},
    {id:'c2',title:'Case two',application_name:'Application B',version:1,status:'not_run',run_id:null,reason:'Demo allowance reached'},
  ],summary:{failed:1,not_run:1}});
  return response(200,{});
}
async function openMixed(props={}) {
  render(<FolderPanel request={vi.fn(request)} report={vi.fn()} demo={false} onOpenApplication={vi.fn()} {...props}/>);
  fireEvent.click(await screen.findByRole('button',{name:/Mixed/}));
  await screen.findByText('Case one');
}

test('creates a nested folder and renames/removes without deleting cases',async()=>{
  await openMixed();
  fireEvent.click(screen.getByText('New subfolder'));
  fireEvent.change(screen.getByLabelText('Folder name'),{target:{value:'New child'}});
  fireEvent.click(screen.getByText('Create folder'));
  await screen.findByRole('button',{name:/New child/});
  expect(calls.find(c=>c.method==='POST').value).toEqual({name:'New child',parent_id:'f1'});
  fireEvent.click(screen.getByText('Rename folder'));
  fireEvent.change(screen.getByLabelText('Folder name'),{target:{value:'Renamed'}});
  fireEvent.click(screen.getByText('Save name'));
  await screen.findByRole('button',{name:/Renamed/});
  fireEvent.click(screen.getByText('Remove folder'));
  await waitFor(()=>expect(calls.some(c=>c.url==='/folders/f1'&&c.method==='DELETE')).toBe(true));
  expect(calls.some(c=>c.method==='DELETE'&&c.url.startsWith('/test-cases/'))).toBe(false);
});

test('moves only the folder, preserving the case application',async()=>{
  await openMixed();
  fireEvent.change(screen.getByLabelText('Move Case one to folder'),{target:{value:'f3'}});
  await waitFor(()=>expect(screen.queryByText('Case one')).toBeNull());
  expect(calls.find(c=>c.url==='/test-cases/c1/folder').value).toEqual({folder_id:'f3'});
  expect(cases[0].app_id).toBe('a1');
});

test('recursive run renders failures and not-run cases separately with per-case reports',async()=>{
  await openMixed();
  fireEvent.click(screen.getByText('Run folder'));
  await screen.findByText('Folder run completed');
  expect(screen.getByText('Failed')).toBeDefined();
  expect(screen.getByText('Not run')).toBeDefined();
  expect(screen.getByText('Demo allowance reached')).toBeDefined();
  expect(screen.getAllByText('Download case report')).toHaveLength(1);
  expect(screen.queryByText('Passed')).toBeNull();
  expect(calls.find(c=>c.url==='/folders/f1/run').value).toEqual({headless:true,session_id:''});
});

test('demo shows cases and running but no mutation or own-browser controls',async()=>{
  await openMixed({demo:true});
  for(const text of ['New folder','Rename folder','Remove folder','Use my own browser (extension)'])
    expect(screen.queryByText(text)).toBeNull();
  expect(screen.queryByLabelText('Move Case one to folder')).toBeNull();
  expect(screen.getByText('Run folder')).toBeDefined();
});

test('own-browser folder run carries the selected session',async()=>{
  await openMixed();
  fireEvent.click(screen.getByRole('checkbox'));
  await screen.findByRole('option',{name:'browser-one'});
  fireEvent.click(screen.getByText('Run folder'));
  await waitFor(()=>expect(calls.some(c=>c.url.endsWith('/run'))).toBe(true));
  expect(calls.find(c=>c.url.endsWith('/run')).value).toEqual({headless:false,session_id:'browser-one'});
});

test('folders open in place, several at once, with subfolders under their parent and no folder-only view',async()=>{
  await openMixed();
  expect(screen.queryByText('Open →')).toBeNull();
  expect(screen.queryByText('All folders')).toBeNull();
  fireEvent.click(screen.getByRole('button',{name:/Archive/}));
  fireEvent.click(screen.getByRole('button',{name:/Nested/}));
  await waitFor(()=>expect(screen.getAllByRole('button',{expanded:true})).toHaveLength(3));
  expect(screen.getByText('Case one')).toBeDefined();
  fireEvent.click(screen.getByRole('button',{name:/Archive/}));
  await waitFor(()=>expect(screen.getAllByRole('button',{expanded:true})).toHaveLength(2));
  expect(screen.getByText('Check the first system')).toBeDefined();
});

test('numbered steps carry the class whose rule insets them inside the card',async()=>{
  await openMixed();
  expect(screen.getByText('Check the first system').closest('ol').className).toBe('case-steps');
  const css=fs.readFileSync('index.html','utf8');
  expect(css).toMatch(/\.case-steps \{[^}]*padding-left:28px/);
});

test('a busy browser is a notice with a manual try again, never an alert or an automatic retry',async()=>{
  runBusy=true;
  await openMixed();
  fireEvent.click(screen.getByText('Run folder'));
  const notice=await screen.findByRole('status');
  expect(notice.textContent).toContain('did not start');
  expect(screen.queryByRole('alert')).toBeNull();
  await new Promise(r=>setTimeout(r,30));
  expect(calls.filter(c=>c.url.endsWith('/run'))).toHaveLength(1);
  fireEvent.click(screen.getByText('Try again'));
  await screen.findByText('Folder run completed');
  expect(calls.filter(c=>c.url.endsWith('/run'))).toHaveLength(2);
  expect(screen.queryByRole('status')).toBeNull();
});

test('an older, slower load never puts a moved case back in its folder',async()=>{
  let hold=false, release;
  const slow=(url,opts)=>{
    if(hold&&url==='/folders/f1/cases'){
      hold=false;
      const stale=cases.filter(c=>c.folder_id==='f1');
      return new Promise(done=>{release=()=>done({ok:true,status:200,json:()=>Promise.resolve({test_cases:stale})});});
    }
    return request(url,opts);
  };
  await openMixed({request:vi.fn(slow)});
  fireEvent.click(screen.getByRole('button',{name:/Mixed/}));
  await waitFor(()=>expect(screen.queryByText('Case one')).toBeNull());
  hold=true;
  fireEvent.click(screen.getByRole('button',{name:/Mixed/}));
  await screen.findByText('Case one');
  fireEvent.change(screen.getByLabelText('Move Case one to folder'),{target:{value:'f3'}});
  await waitFor(()=>expect(screen.queryByText('Case one')).toBeNull());
  release();
  await new Promise(r=>setTimeout(r,30));
  expect(screen.queryByText('Case one')).toBeNull();
});

test('failed loading is visible instead of an empty successful view',async()=>{
  render(<FolderPanel request={()=>response(503,{detail:'Service unavailable'})} demo={false}/>);
  expect((await screen.findByRole('alert')).textContent).toContain('Service unavailable');
});
