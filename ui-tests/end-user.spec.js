const { test, expect } = require('@playwright/test');

test('signed-out users see the sign-in landing state', async ({ page }) => {
  await page.route('**/config', route => route.fulfill({ json: {} }));
  await page.goto('/');

  await expect(page.getByRole('button', { name: 'Sign in' }).first()).toBeVisible();
  await expect(page.getByText('Sign in to search tee times')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Create an account' })).toBeVisible();
});

test('signed-in users see the tee-time search form', async ({ page }) => {
  await page.addInitScript(() => sessionStorage.setItem('access_token', 'ui-test-token'));
  await page.route('**/config', route => route.fulfill({
    json: { default_date: '2026-12-01', default_search_zip: '02169' },
  }));
  await page.route('**/admin', route => route.fulfill({ json: { admin: false } }));
  await page.goto('/');

  await expect(page.locator('#date')).toBeVisible();
  await expect(page.locator('#zip')).toHaveValue('02169');
  await expect(page.locator('#radius')).toHaveValue('25');
  await expect(page.locator('#players')).toHaveValue('2');
  await expect(page.getByRole('button', { name: 'Search Tee Times' })).toBeVisible();
});
