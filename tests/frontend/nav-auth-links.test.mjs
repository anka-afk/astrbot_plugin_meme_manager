import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import test from "node:test";
import vm from "node:vm";

const uiSource = fs.readFileSync(
  path.resolve("pages/app/shared/ui.js"),
  "utf8",
);

function loadUiRuntime(urlString, apiGetImpl) {
  const url = new URL(urlString);
  const links = [
    { dataset: { navTarget: "../catalog/index.html", navView: "catalog" }, href: "" },
    { dataset: { navTarget: "../settings/index.html" }, href: "" },
  ];
  const makeStubElement = () => ({
    className: "",
    textContent: "",
    innerHTML: "",
    dataset: {},
    classList: { add() {}, remove() {}, contains: () => false },
    setAttribute() {},
    getAttribute: () => null,
    addEventListener() {},
    querySelector: () => makeStubElement(),
    append() {},
    prepend() {},
    replaceChildren() {},
    remove() {},
  });
  const document = {
    body: makeStubElement(),
    querySelector: () => null,
    querySelectorAll: (selector) => (selector === "a[data-nav-target]" ? links : []),
    getElementById: () => null,
    createElement: () => makeStubElement(),
    addEventListener() {},
  };
  const window = {
    AstrBotPluginPage: { apiGet: apiGetImpl },
    setTimeout,
  };
  const context = {
    window,
    document,
    location: {
      href: url.href,
      pathname: url.pathname,
      search: url.search,
    },
    URL,
    URLSearchParams,
    MutationObserver: class {
      observe() {}
    },
    console,
  };
  vm.runInNewContext(uiSource, context);
  return { memeUI: window.MemeUI, links };
}

test("AstrBot v4.30+ 路径令牌页面跳过 bridge/auth_token 且不向导航链接追加会话 JWT", async () => {
  let called = 0;
  const { memeUI, links } = loadUiRuntime(
    "https://bot.example/api/v1/plugins/meme_manager/views/app/_t/scoped-view-token/a_manage/index.html?theme=dark",
    async () => {
      called += 1;
      return { token: "admin-session-jwt" };
    },
  );

  await memeUI.applySecureNavLinks();

  assert.equal(called, 0);
  assert.equal(memeUI.navAuthToken, "");
  assert.equal(
    links[0].href,
    "https://bot.example/api/v1/plugins/meme_manager/views/app/_t/scoped-view-token/catalog/index.html?theme=dark&view=catalog",
  );
  assert.equal(
    links[1].href,
    "https://bot.example/api/v1/plugins/meme_manager/views/app/_t/scoped-view-token/settings/index.html?theme=dark",
  );
  assert.ok(!links[0].href.includes("asset_token="));
  assert.ok(!links[1].href.includes("asset_token="));
});

test("旧版无路径令牌页面保留 bridge/auth_token 回退逻辑", async () => {
  let called = 0;
  const { memeUI, links } = loadUiRuntime(
    "https://bot.example/api/plugin/page/meme_manager/app/a_manage/index.html?theme=light",
    async (endpoint) => {
      called += 1;
      assert.equal(endpoint, "bridge/auth_token");
      return { token: "legacy-token" };
    },
  );

  await memeUI.applySecureNavLinks();

  assert.equal(called, 1);
  assert.equal(memeUI.navAuthToken, "legacy-token");
  assert.equal(
    links[0].href,
    "https://bot.example/api/plugin/page/meme_manager/app/catalog/index.html?theme=light&view=catalog&asset_token=legacy-token",
  );
  assert.equal(
    links[1].href,
    "https://bot.example/api/plugin/page/meme_manager/app/settings/index.html?theme=light&asset_token=legacy-token",
  );
});
