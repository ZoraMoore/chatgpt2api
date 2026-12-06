import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const events = {
  request: 'chatgpt2api:image-transport:request',
  state: 'chatgpt2api:image-transport:state',
  change: 'chatgpt2api:image-transport:change',
};
class CustomEvent extends Event {
  constructor(type, options = {}) { super(type); this.detail = options.detail; }
}

function makeStore(initial) {
  let state = initial;
  const listeners = new Set();
  return {
    getState: () => state,
    setState(update) {
      state = { ...state, ...update };
      for (const listener of listeners) listener(state);
    },
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
  };
}

function attachBridge(window, store, filename, variable) {
  const directory = path.join(root, 'web_dist/_next/static/chunks');
  // 发布时按内容哈希换名；测试跟随实际发布资源，避免只验证旧缓存文件。
  const published = fs.readdirSync(directory).filter(name => name.startsWith(`${filename.slice(0, -3)}-image-transport-`));
  assert.ok(published.length <= 1, 'only one published image transport chunk may exist');
  const source = fs.readFileSync(path.join(directory, published[0] || filename), 'utf8');
  const marker = source.match(/\/\* image-transport bridge:start \*\/([\s\S]*?)\/\* image-transport bridge:end \*\//);
  assert.ok(marker, `${filename} must connect the existing settings store`);
  vm.runInNewContext(marker[1], { window, CustomEvent, [variable]: store });
}

for (const [filename, variable] of [['10p1zjrwfyqvw.js', 'g'], ['03bl833~.m285.js', 'f']]) {
  test(`${filename}: 全局模式保留其他未保存配置，不通过事件泄露密钥`, () => {
    const window = new EventTarget();
    const store = makeStore({ config: { image_transport: 'voice', proxy: 'unsaved', auth_key: 'fixture-secret' } });
    const states = [];
    window.addEventListener(events.state, event => states.push(event.detail));
    attachBridge(window, store, filename, variable);
    window.dispatchEvent(new CustomEvent(events.change, { detail: { mode: 'conversation' } }));
    assert.equal(store.getState().config.image_transport, 'conversation');
    assert.equal(store.getState().config.proxy, 'unsaved');
    assert.equal(store.getState().config.auth_key, 'fixture-secret');
    assert.deepEqual(Object.keys(states.at(-1)).sort(), ['error', 'loading', 'mode', 'saving']);
    assert.equal(JSON.stringify(states).includes('fixture-secret'), false);
    assert.equal(JSON.stringify(states).includes('unsaved'), false);
    for (const mode of ['invalid', '', null, {}, 'VOICE']) {
      window.dispatchEvent(new CustomEvent(events.change, { detail: { mode } }));
    }
    assert.equal(store.getState().config.image_transport, 'conversation');
  });

  test(`${filename}: 加载完成前不修改配置，保存期间不允许再次变更`, () => {
    const window = new EventTarget();
    const store = makeStore({ config: null, isLoadingConfig: true });
    const states = [];
    window.addEventListener(events.state, event => states.push(event.detail));
    attachBridge(window, store, filename, variable);
    window.dispatchEvent(new CustomEvent(events.change, { detail: { mode: 'conversation' } }));
    assert.equal(store.getState().config, null);
    assert.equal(states.at(-1).loading, true);
    store.setState({ config: { image_transport: 'conversation' }, isLoadingConfig: false });
    assert.equal(states.at(-1).mode, 'conversation');
    store.setState({ isSavingConfig: true });
    window.dispatchEvent(new CustomEvent(events.change, { detail: { mode: 'voice' } }));
    assert.equal(store.getState().config.image_transport, 'conversation');
    assert.equal(states.at(-1).saving, true);
  });
}

class Element extends EventTarget {
  constructor(tagName) { super(); this.tagName = tagName; this.children = []; this.attributes = {}; this.textContent = ''; }
  append(...items) { for (const item of items) { item.parentElement = this; this.children.push(item); } }
  insertBefore(item, sibling) {
    item.parentElement = this;
    this.children.splice(this.children.indexOf(sibling), 0, item);
  }
  setAttribute(name, value) { this.attributes[name] = String(value); }
}

function fixture() {
  const window = new EventTarget();
  const body = new Element('body');
  const grid = new Element('div');
  const field = new Element('div');
  const label = new Element('label');
  label.textContent = '图片轮询超时';
  field.append(label); grid.append(field); body.append(grid);
  const nodes = () => { const result = []; const walk = node => { result.push(node); node.children.forEach(walk); }; walk(body); return result; };
  const document = {
    body,
    createElement: tag => new Element(tag),
    getElementById: id => nodes().find(node => node.id === id) || null,
    querySelectorAll: tag => nodes().filter(node => node.tagName === tag),
  };
  const location = { pathname: '/settings/' };
  let observe;
  class MutationObserver { constructor(callback) { observe = callback; } observe() {} }
  const context = { window, document, location, MutationObserver, CustomEvent };
  const run = () => {
    const filename = path.join(root, 'web/image-transport-settings.js');
    assert.ok(fs.existsSync(filename), 'global mode control must exist');
    vm.runInNewContext(fs.readFileSync(filename, 'utf8'), context);
  };
  return { window, body, grid, location, document, nodes, run, changed: () => observe() };
}

test('控件同步服务器模式、客户端导航不重复挂载，并复用原有保存流程', () => {
  const ui = fixture();
  const store = makeStore({ config: { image_transport: 'conversation' } });
  attachBridge(ui.window, store, '10p1zjrwfyqvw.js', 'g');
  ui.location.pathname = '/image';
  ui.run();
  assert.equal(ui.document.getElementById('image-transport-settings'), null);
  ui.location.pathname = '/settings';
  ui.changed();
  const selector = ui.document.getElementById('image-transport-mode');
  assert.ok(selector);
  assert.equal(selector.value, 'conversation');
  assert.equal(selector.disabled, false);
  ui.changed(); ui.changed();
  assert.equal(ui.nodes().filter(node => node.id === 'image-transport-settings').length, 1);
  assert.deepEqual(selector.children.map(node => [node.value, node.textContent]), [['voice', '语音模式'], ['conversation', '普通会话模式']]);
  selector.value = 'voice';
  selector.dispatchEvent(new Event('change'));
  assert.equal(store.getState().config.image_transport, 'voice');
  assert.equal(ui.document.querySelectorAll('button').length, 0);
  assert.ok(ui.nodes().some(node => node.textContent.includes('在途请求保持原模式')));
});

test('控件在加载、保存与配置读取失败时禁用；桥接晚于脚本加载也能恢复', () => {
  const ui = fixture();
  ui.run();
  const selector = ui.document.getElementById('image-transport-mode');
  assert.equal(selector.disabled, true);
  const store = makeStore({ config: null, isLoadingConfig: true });
  attachBridge(ui.window, store, '03bl833~.m285.js', 'f');
  assert.equal(selector.disabled, true);
  store.setState({ config: { image_transport: 'voice' }, isLoadingConfig: false });
  assert.equal(selector.value, 'voice');
  assert.equal(selector.disabled, false);
  store.setState({ isSavingConfig: true });
  assert.equal(selector.disabled, true);
  store.setState({ config: null, isSavingConfig: false });
  assert.equal(selector.disabled, true);
  assert.ok(ui.document.getElementById('image-transport-status').textContent.includes('失败'));
});
