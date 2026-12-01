// Offline browser checks for Photo auto-contrast, GIF import and image adjustments.
const { chromium } = require("playwright");
const fs = require("node:fs"),
  http = require("node:http"),
  assert = require("node:assert/strict"),
  path = require("node:path");
const root = path.resolve(__dirname, "../.."),
  assets = path.join(root, "custom_components/hello_fairy_ble/frontend");

const html = `<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><style>html,body{margin:0;height:100%;font-family:system-ui}</style></head><body><hello-fairy-canvas-editor></hello-fairy-canvas-editor><script type="module">
import '/editor.js';
window.editor = document.querySelector('hello-fairy-canvas-editor');
window.calls = [];
editor.setConfig({ curtains: [{ name: 'Curtain 1', address: 'AA:BB:CC:DD:EE:01' }] });
editor.hass = {
  services: { hello_fairy_ble: { set_frame: {}, set_two_picture_animation: {}, set_diy_playback: {} } },
  callService: async (...args) => calls.push(args),
};
</script></body></html>`;

function makeTwoFrameGif() {
  // 2x2 GIF89a with 4-color GCT: Red, Green, Blue, White; 2 frames (Red, Green).
  const gct = [255, 0, 0, 0, 255, 0, 0, 0, 255, 255, 255, 255];
  const header = [
    0x47, 0x49, 0x46, 0x38, 0x39, 0x61, 2, 0, 2, 0, 0xf1, 0, 0, ...gct,
  ];
  const frame = (colorIdx) => {
    // min_code_size=2 -> 3-bit codes; emit clear(4) before code table hits 8
    const codes = [4, colorIdx, colorIdx, 4, colorIdx, colorIdx, 5];
    const bytes = [];
    let buf = 0,
      bits = 0;
    for (const c of codes) {
      buf |= c << bits;
      bits += 3;
      while (bits >= 8) {
        bytes.push(buf & 255);
        buf >>= 8;
        bits -= 8;
      }
    }
    if (bits > 0) bytes.push(buf & 255);
    return [
      0x21,
      0xf9,
      0x04,
      0x00,
      0x0a,
      0x00,
      0x00,
      0x00,
      0x2c,
      0,
      0,
      0,
      0,
      2,
      0,
      2,
      0,
      0,
      2,
      bytes.length,
      ...bytes,
      0,
    ];
  };
  return Buffer.from([...header, ...frame(0), ...frame(1), 0x3b]);
}

const server = http.createServer((req, res) => {
  const name = req.url.split("?")[0];
  if (
    /^\/[a-z-]+\.js$/.test(name) &&
    fs.existsSync(path.join(assets, name.slice(1)))
  ) {
    res.setHeader("Content-Type", "text/javascript");
    res.end(fs.readFileSync(path.join(assets, name.slice(1))));
  } else {
    res.setHeader("Content-Type", "text/html");
    res.end(html);
  }
});

let browser;
const checks = [];
async function check(name, fn) {
  await fn();
  checks.push(name);
  console.log("PASS", name);
}

(async () => {
  await new Promise((r) => server.listen(0, "127.0.0.1", r));
  browser = await chromium.launch({
    headless: true,
    channel: process.env.PW_CHANNEL || undefined,
  });
  const page = await browser.newPage({ viewport: { width: 1200, height: 950 } });
  const errors = [];
  page.on("pageerror", (e) => errors.push(e.message));
  await page.goto("http://127.0.0.1:" + server.address().port);
  await page.waitForFunction(() => editor._pixels?.length === 400);
  const e = page.locator("hello-fairy-canvas-editor");

  await check(
    "Photo auto-contrast separates dark brown shadows and highlights instead of turning all red",
    async () => {
      const facePng = Buffer.from(
        await page.evaluate(() => {
          const c = document.createElement("canvas");
          c.width = c.height = 20;
          const x = c.getContext("2d");
          x.fillStyle = "rgb(175, 95, 65)";
          x.fillRect(0, 0, 20, 20);
          x.fillStyle = "rgb(45, 22, 15)";
          x.fillRect(5, 10, 10, 6);
          x.fillStyle = "rgb(245, 195, 170)";
          x.fillRect(5, 0, 10, 4);
          return c.toDataURL().split(",")[1];
        }),
        "base64",
      );
      await e.locator("#image-file").setInputFiles({
        name: "kekw.png",
        mimeType: "image/png",
        buffer: facePng,
      });
      await page.waitForFunction(
        () => !editor._loading && !editor._$("image-adjust").hidden,
      );
      const photoPixels = await page.evaluate(() => editor._pixels.slice());
      assert.equal(photoPixels[12 * 20 + 10], 254); // dark mouth is OFF
      assert.equal(photoPixels[1 * 20 + 10], 255); // bright forehead is WHITE
      assert.ok(photoPixels[7 * 20 + 10] <= 20); // midtone skin is warm hue

      await e.locator("#image-mode").selectOption("vivid");
      const vividPixels = await page.evaluate(() => editor._pixels.slice());
      assert.equal(vividPixels.includes(254), false); // classic vivid maps everything to hue
      assert.equal(await page.evaluate(() => calls.length), 0);
    },
  );

  await check(
    "Animated GIF loads directly into two-picture Animation mode with frame selectors",
    async () => {
      await e.locator("#image-file").setInputFiles({
        name: "party.gif",
        mimeType: "image/gif",
        buffer: makeTwoFrameGif(),
      });
      await page.waitForFunction(
        () =>
          !editor._loading &&
          editor._designKind === "animation" &&
          !editor._$("gif-frames").hidden,
      );
      const frames = await page.evaluate(() => editor._animationFrames);
      assert.ok(frames[0].every((v) => v === 0));
      assert.ok(frames[1].every((v) => v === 60));
      assert.equal(await page.evaluate(() => calls.length), 0);
    },
  );

  await check("No phone overflow with image adjustments visible", async () => {
    await page.setViewportSize({ width: 390, height: 1100 });
    assert.equal(
      await page.evaluate(() => document.documentElement.scrollWidth),
      390,
    );
  });

  assert.deepEqual(errors, []);
  console.log("ALL", checks.length, "IMAGE UPLOAD CHECKS PASSED");
})()
  .catch((err) => {
    console.error(err);
    process.exitCode = 1;
  })
  .finally(async () => {
    await browser?.close();
    server.close();
  });
