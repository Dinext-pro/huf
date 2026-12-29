describe('Huf after an upgrade', () => {
  it('loads the Agents page and both embed modules', () => {
    const password = Cypress.env('adminPassword');
    expect(Boolean(password), 'Cypress login is configured').to.equal(true);
    cy.request({
      method: 'POST',
      url: '/api/method/login',
      body: { usr: Cypress.env('loginUser') || 'Administrator', pwd: password },
      log: false,
    });

    cy.visit('/huf/agents');
    cy.contains('h1', 'Agents').should('be.visible');

    cy.request('/assets/huf/embed/manifest.json').its('body').should('include', {
      element: 'huf-flow-builder',
      file: 'huf-flow-builder.js',
      contract: '1.2',
    });

    cy.window().then(async (win) => {
      const importFromSite = win.Function('url', 'return import(url)');
      await importFromSite('/assets/huf/embed/huf-flow-builder.js');
      expect(win.customElements.get('huf-flow-builder')).to.be.a('function');
      const voice = await importFromSite('/assets/huf/embed/huf-realtime-voice.js');
      expect(voice.createHufVoiceCall).to.be.a('function');
    });
  });
});
