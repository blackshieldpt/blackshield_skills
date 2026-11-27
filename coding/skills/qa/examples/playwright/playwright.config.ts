// Config for the sample `coding:qa` channel only; the project's own e2e config is untouched.
// No `webServer`: the channel must drive the app the skill started, never a server of its own.
// No retries: a retry would repeat steps that change state.
// One criterion gets 5 minutes, each action 10 s and each page load 30 s, so a stuck step
// fails the run (the skill then reports NOT RUN) instead of hanging.
// Service workers are blocked so the page's requests reach the spec's route and request checks.
import { defineConfig } from '@playwright/test';

export default defineConfig({
  testDir: '.',
  testMatch: 'channel.spec.ts',
  workers: 1,
  retries: 0,
  timeout: 300_000,
  reporter: 'list',
  use: {
    headless: true,
    trace: 'off',
    screenshot: 'off',
    video: 'off',
    actionTimeout: 10_000,
    navigationTimeout: 30_000,
    serviceWorkers: 'block',
  },
});
