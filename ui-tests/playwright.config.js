const { defineConfig } = require('@playwright/test');

module.exports = defineConfig({
  testDir: '.',
  webServer: {
    command: 'python -m uvicorn app.main:app --host 127.0.0.1 --port 8000',
    cwd: '..',
    url: 'http://127.0.0.1:8000/',
    reuseExistingServer: !process.env.CI,
  },
  use: {
    baseURL: 'http://127.0.0.1:8000',
    screenshot: 'only-on-failure',
  },
});
