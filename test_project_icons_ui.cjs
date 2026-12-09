const assert = require('node:assert/strict');
const fs = require('node:fs');
const {chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

(async () => {
  const browser = await chromium.launch({headless:true});
  try {
    for (const width of [390, 1280]) {
      const page = await browser.newPage({viewport:{width, height:844}});
      await page.setContent(`
        <!DOCTYPE html>
        <html>
        <head><meta charset="utf-8"></head>
        <body>
          <div class="shell">
            <button id="archive-filter"></button>
            <button id="sort-filter"></button>
            <nav id="nav-projects" class="project-list"></nav>
            <section class="dashboard"><div id="dashboard-projects" class="project-list"></div></section>
          </div>
        </body>
        </html>
      `);
      await page.addStyleTag({content: fs.readFileSync('app.css', 'utf8')});

      await page.addScriptTag({
        content: `
          ${fs.readFileSync('app.js', 'utf8')}
        `
      });

      // Populate state after app.js defines state
      await page.evaluate(() => {
        state.projects = [
          {id: 'proj-with-icon', name: 'sample-notes App', icon_url: 'data:image/svg+xml;utf8,<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"></svg>'},
          {id: 'proj-fallback', name: 'Tanam Snap', icon_url: null},
        ];
        state.threads = [
          {id: 't1', title: 'Task 1', project_id: 'proj-with-icon', project_name: 'sample-notes App', agent: 'codex', activity_status: 'working'},
          {id: 't2', title: 'Task 2', project_id: 'proj-fallback', project_name: 'Tanam Snap', agent: 'codex', activity_status: 'done'},
        ];
        state.archived = false;
        state.query = '';
        state.sort = 'alpha';
        state.expanded = new Set(['proj-with-icon', 'proj-fallback']);
        state.loadedMore = new Set();
        renderProjects();
      });

      // Assertions on #nav-projects
      const navGroupWithIcon = page.locator('#nav-projects details[data-project="proj-with-icon"]');
      assert.equal(await navGroupWithIcon.count(), 1);

      const navSummaryWithIcon = navGroupWithIcon.locator('summary');
      const iconImg = navSummaryWithIcon.locator('.project-icon-slot img.project-icon');
      assert.equal(await iconImg.count(), 1);
      assert((await iconImg.getAttribute('src')).startsWith('data:image/svg+xml'));

      // Verify DOM order: icon is BEFORE project-name, status dot is AFTER project-name
      const orderWithIcon = await navSummaryWithIcon.evaluate(el => {
        const children = Array.from(el.children);
        const iconIdx = children.findIndex(c => c.classList.contains('project-icon-slot'));
        const nameIdx = children.findIndex(c => c.classList.contains('project-name'));
        const dotIdx = children.findIndex(c => c.classList.contains('dot'));
        const countIdx = children.findIndex(c => c.classList.contains('project-count'));
        return {iconIdx, nameIdx, dotIdx, countIdx};
      });

      assert(orderWithIcon.iconIdx < orderWithIcon.nameIdx, 'Icon slot must be to the left of project name');
      assert(orderWithIcon.nameIdx < orderWithIcon.dotIdx, 'Status dot must be to the right of project name');
      assert(orderWithIcon.dotIdx < orderWithIcon.countIdx, 'Status dot must be before project count');

      // Assertions on fallback project
      const navGroupFallback = page.locator('#nav-projects details[data-project="proj-fallback"]');
      const navSummaryFallback = navGroupFallback.locator('summary');
      const fallbackBadge = navSummaryFallback.locator('.project-icon-slot .project-fallback-icon');
      assert.equal(await fallbackBadge.count(), 1);
      assert.equal((await fallbackBadge.innerText()).trim(), 'T');

      const orderFallback = await navSummaryFallback.evaluate(el => {
        const children = Array.from(el.children);
        const iconIdx = children.findIndex(c => c.classList.contains('project-icon-slot'));
        const nameIdx = children.findIndex(c => c.classList.contains('project-name'));
        const dotIdx = children.findIndex(c => c.classList.contains('dot'));
        return {iconIdx, nameIdx, dotIdx};
      });
      assert(orderFallback.iconIdx < orderFallback.nameIdx, 'Fallback icon must be to the left of project name');
      assert(orderFallback.nameIdx < orderFallback.dotIdx, 'Status dot must be to the right of project name');

      // Test image onerror fallback replacement
      await page.evaluate(() => {
        const img = document.querySelector('#nav-projects details[data-project="proj-with-icon"] img.project-icon');
        img.dispatchEvent(new Event('error'));
      });

      const replacedBadge = navSummaryWithIcon.locator('.project-icon-slot .project-fallback-icon');
      assert.equal(await replacedBadge.count(), 1);
      assert.equal((await replacedBadge.innerText()).trim(), 'W');

      // Verify dashboard styling
      const dashboardIconSlot = page.locator('#dashboard-projects .project-card[data-project="proj-fallback"] .project-icon-slot');
      const cardContentWidth = await page.locator('#dashboard-projects .project-card[data-project="proj-fallback"]').evaluate(card => card.clientWidth - parseFloat(getComputedStyle(card).paddingLeft) - parseFloat(getComputedStyle(card).paddingRight));
      if (cardContentWidth > 200) {
        const slotBox = await dashboardIconSlot.boundingBox();
        assert(slotBox.width >= 20, 'Dashboard icon slot should have proper size');
      } else {
        assert.equal(await dashboardIconSlot.isHidden(), true, 'Narrow cards give the icon space to the project name');
      }
    }

    console.log('Project icons browser UI tests passed at 390px and 1280px');
  } finally {
    await browser.close();
  }
})();
