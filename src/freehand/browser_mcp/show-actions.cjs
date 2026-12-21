// Applied by Playwright MCP to each tab. Visible in the live window without recording video.
exports.default = async ({ page }) => {
  await page.screencast.showActions({
    cursor: 'pointer',
    duration: 1100,
    style: {
      title: 'display:none',
      highlight: 'outline:4px solid #ff5b22;outline-offset:3px;border-radius:8px;background:#ff84212b',
      point: 'width:22px;height:22px;border-radius:50%;background:#ff551c;'
        + 'box-shadow:0 0 0 5px #fff,0 0 0 10px #ff5b2266',
    },
  });
};
