import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import vm from "node:vm";
import { decisionSecrets, describeSetup } from "../../pages/app/settings/setup-state.js";

const source = await readFile(
  new URL("../../pages/app/settings/config.js", import.meta.url),
  "utf8",
);
const declarations = source.slice(
  source.indexOf("  const combinationNames = {"),
  source.indexOf("  const labels = {"),
);
const { groups } =
  vm.runInNewContext(
    `${declarations}; ({groups})`,
  );
const providers = {
  chat: [
    { id: "chat-main", model: "Chat" },
    { id: "vision", model: "Vision" },
  ],
  embedding: [{ id: "embed", model: "Embedding" }],
};
const defaults = {
  "semantic.enabled": false,
  "generation.emotion.llm.enabled": false,
  "generation.emotion.llm.backend": "chat",
  "semantic.query.source": "generated",
  "auto_collect.enabled": false,
  "auto_collect.manual_review": true,
  "decision_service.base_url": "https://system-one.dev/v1",
};

const describe = (values = {}, options = {}) => describeSetup(
  { ...defaults, ...values },
  { providers, tokenConfigured: false,
    defaultPack: { id: "pack", name: "默认包" },
    semanticStatus: { index_ready: true, semantic_caption_complete: true }, ...options },
);

test("active consumers require their own models while inactive drafts stay editable", () => {
  assert.equal(describe().selectionIssues.length, 0);
  const values = { "generation.emotion.llm.enabled": true,
    "generation.emotion.llm.backend": "decision" };
  assert.deepEqual(describe(values).selectionIssues.map(item => item.path),
    ["decision_service.token", "decision_service.model"]);
  assert.equal(describe({ ...values, "decision_service.model": "model" },
    { tokenConfigured: true }).selectionIssues.length, 0);
  const semantic = { "semantic.enabled": true, "generation.emotion.llm.enabled": true,
    "semantic.query.source": "reply_text", "semantic.query.provider_id": "hidden-missing",
    "semantic.embedding_provider_id": "embed" };
  assert.equal(describe(semantic).selectionIssues.length, 0);
  assert.equal(describe(semantic, { semanticStatus: null }).preparationWarning, true);
  assert.equal(describe({ ...semantic, "generation.emotion.llm.provider_id": "manual" },
    { providers: {chat: [], embedding: []}, providerListErrors: ["chat", "embedding"] }
  ).selectionIssues.length, 0);
  const secret = "private-secret";
  const feedback = describe({ ...values, "decision_service.token": secret,
    "decision_service.base_url": `https://user:${secret}@example.test` });
  assert.ok(!JSON.stringify(feedback).includes(secret));
});

test("every persisted field has exactly one editable group", async () => {
  const schema = JSON.parse(
    await readFile(new URL("../../_conf_schema.json", import.meta.url), "utf8"),
  );
  function visit(items, prefix = "") {
    for (const [key, spec] of Object.entries(items)) {
      const path = prefix ? `${prefix}.${key}` : key;
      if (spec.type === "object") visit(spec.items, path);
      else
        assert.equal(
          groups.filter((group) =>
            group.prefixes.some((part) =>
              part.endsWith(".") ? path.startsWith(part) : path === part,
            ),
          ).length,
          1,
          path,
        );
    }
  }
  visit(schema);

});

test("category and tool-only modes advertise search when an index is usable", () => {
  assert.match(describe().requestNote, /有可用索引时可按需搜图/);
  const toolOnly = {
    "generation.emotion.tool_only": true,
    "generation.emotion.llm.enabled": true,
    "generation.emotion.llm.backend": "decision",
  };
  const setup = describe(toolOnly);
  assert.equal(setup.selectionIssues.length, 0);
  assert.match(setup.requestNote, /有可用索引时可按需搜图/);
});

test("tool-only marks category prompt settings as no-tool fallbacks", () => {
  const start = source.indexOf("      const toolOnlyFallback =");
  const end = source.indexOf("\n      }", source.indexOf(
    'card.querySelector(".config-card-header").append(inactive);', start,
  )) + 8;
  assert.ok(start >= 0 && end > start);
  function inactiveText(groupId, toolOnly) {
    const notices = [];
    const card = {
      hidden: false,
      querySelector: () => ({
        append: (node) => notices.push(node.textContent),
        remove: () => {},
      }),
    };
    vm.runInNewContext(`(() => {${source.slice(start, end)}})()`, {
      card,
      group: { id: groupId, when: "reply-category" },
      toolOnly,
      semantic: false,
      conditions: { "reply-category": true },
      selectedProvider: "stardots",
      document: { createElement: () => ({}) },
    });
    return notices[0];
  }
  for (const id of [
    "prompts", "quantity-guidance", "category-example", "reply-example",
  ])
    assert.equal(inactiveText(id, true), "无工具回退时使用");
  assert.equal(inactiveText("prompts", false), undefined);
});

test("脱敏账户允许再次保存，清除或错误草稿仍被拦截", () => {
  const fields = new Map(Object.entries({
    ...defaults,
    "generation.emotion.llm.enabled": true,
    "generation.emotion.llm.backend": "decision",
    "decision_service.provider": "cloudflare",
    "decision_service.account_id": "",
    "decision_service.token": "",
    "decision_service.model": "clef-flash",
  }).map(([path, value]) => [path, {value, configured: true}]));
  const start = source.indexOf("    const setup = describeSetup(", source.indexOf('form.addEventListener("submit"'));
  const end = source.indexOf("    configState.busy = true;", start);
  for (const [path, value, expected] of [
    ["decision_service.timeout", 20, ""],
    ["decision_service.account_id", "", "decision_service.account_id"],
    ["decision_service.account_id", "   ", "decision_service.account_id"],
    ["decision_service.account_id", "bad-id", "decision_service.account_id"],
    ["decision_service.token", "", "decision_service.token"],
  ]) {
    let error = "";
    vm.runInNewContext(`(() => {${source.slice(start, end)}})()`, {
      fields, changes: new Map([[path, value]]), providers, describeSetup, decisionSecrets,
      showFieldError: (path) => { error = path; },
    });
    assert.equal(error, expected);
  }
});

test("dimension edits preserve hidden drafts and revert the original persisted flags", () => {
  const paths = ["semantic.enabled", "generation.emotion.llm.enabled"];
  for (const savedSemantic of [false, true])
    for (const savedPost of [false, true]) {
      const fields = new Map(paths.map((path, index) =>
        [path, { value: [savedSemantic, savedPost][index] }]));
      const draft = ["semantic.query.provider_id", "draft-provider"];
      const changes = new Map([draft]);
      const method = {
        name: "selection-method",
        checked: true,
        value: savedSemantic ? "semantic" : "category",
      };
      const timing = {
        name: "selection-agent",
        checked: true,
        value: savedPost ? "assisted" : "reply",
      };
      const handlers = [];
      method.addEventListener = timing.addEventListener = (_type, handler) =>
        handlers.push(handler);
      const context = vm.createContext({
        dimensionInputs: [method, timing],
        loaded: true,
        configState: { busy: false },
        modePaths: paths,
        controls: new Map(paths.map((path) => [path, {}])),
        fields,
        changes,
        updateState() {},
        updateView() {},
        form: {
          querySelector: (selector) =>
            selector.includes("selection-method") ? method : timing,
        },
      });
      const start = source.lastIndexOf("  for (const input of dimensionInputs) {");
      vm.runInContext(
        source.slice(
          start,
          source.indexOf("  function applyLocationHash()", start),
        ),
        context,
      );
      for (const [index, input, changed, original] of [
        [0, method, savedSemantic ? "category" : "semantic", savedSemantic ? "semantic" : "category"],
        [1, timing, savedPost ? "reply" : "assisted", savedPost ? "assisted" : "reply"],
      ]) {
        input.value = changed;
        handlers[index]();
        assert.equal(changes.get(paths[index]), !fields.get(paths[index]).value);
        assert.equal(changes.has(paths[1 - index]), false);
        input.value = original;
        handlers[index]();
        assert.deepEqual([...changes], [draft]);
      }
    }
});

test("百炼和中国科大使用各自的密钥和固定模型，保留其他提供方草稿", () => {
  const fields = new Map([
    ["decision_service.token", { configured: true }],
    ["decision_service.bailian_token", { configured: true }],
  ]);
  const changes = new Map([["decision_service.provider", "ustc"]]);
  const values = {
    "generation.emotion.llm.enabled": true,
    "generation.emotion.llm.backend": "decision",
    "decision_service.base_url": "",
    "decision_service.model": "clef",
  };
  const setup = () => describe({ ...values, ...Object.fromEntries(changes) },
    decisionSecrets(fields, changes));
  assert.equal(setup().decisionModel, "decision");
  assert.deepEqual(setup().serviceIssues.map(x => x.path), ["decision_service.ustc_token"]);
  changes.set("decision_service.ustc_token", "campus-fixture");
  assert.deepEqual(setup().serviceIssues, []);
  changes.set("decision_service.provider", "bailian");
  assert.equal(setup().decisionModel, "decision-model");
  assert.deepEqual(setup().serviceIssues.map(x => x.path), ["decision_service.bailian_workspace_id"]);
  changes.set("decision_service.bailian_workspace_id", "ws-demo");
  assert.deepEqual(setup().serviceIssues, []);
  changes.set("decision_service.bailian_token", "");
  assert.deepEqual(setup().serviceIssues.map(x => x.path), ["decision_service.bailian_token"]);
  changes.set("decision_service.provider", "systemone");
  assert.equal(setup().decisionModel, "clef");
});
