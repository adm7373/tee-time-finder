const { test, expect } = require('@playwright/test');

test('admin course inventory keeps its actions inside the card', async ({ page }) => {
  await page.addInitScript(() => sessionStorage.setItem('access_token', 'ui-test-token'));
  await page.route('**/config', route => route.fulfill({ json: { default_date: '2026-12-01' } }));
  await page.route('**/admin', route => route.fulfill({ json: { admin: true, steps: [] } }));
  await page.route('**/admin/users', route => route.fulfill({ json: { users: [] } }));
  await page.route('**/admin/courses', route => route.fulfill({ json: {
    metrics: { total: 1, searchable: 1 },
    courses: [{
      pk: 'course#furnace-brook-golf-club',
      name: 'Furnace Brook Golf Club',
      provider: 'teeitup-confirmed',
      searchable: true,
      facility_id: '9870',
      x_be_alias: 'furnace-brook-golf-club',
      distance_from_zip: 1.2,
      lat: '42.2567',
      lon: '-71.0240',
      hidden: false,
    }, {
      pk: 'course#private-country-club',
      name: 'Private Country Club',
      provider: 'unknown',
      searchable: false,
      hidden: true,
    }],
  } }));

  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto('/');
  await page.getByRole('button', { name: /Admin Console/ }).click();
  await page.getByText('Course Inventory').waitFor();
  await page.getByRole('button', { name: 'Exclude' }).waitFor();
  await expect(page.getByText('Excluded from search')).toBeVisible();

  const card = page.getByText('Course Inventory').locator('xpath=../../..');
  const actions = page.getByRole('button', { name: 'Exclude' });
  const cardBox = await card.boundingBox();
  const actionsBox = await actions.boundingBox();
  expect(actionsBox.x + actionsBox.width).toBeLessThanOrEqual(cardBox.x + cardBox.width);
  await expect(actions).toBeVisible();
});
