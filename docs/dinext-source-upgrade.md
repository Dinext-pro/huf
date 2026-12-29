# Dinext upgrade to Huf v1.0.0-beta.13

The fork incorporates upstream commit `f579de2d310fe98c945c16c6fa8d15686001621e`. The beta.13 tag includes beta.12. [Release notes](https://github.com/tridz-dev/huf/releases/tag/v1.0.0-beta.13)

Upstream rewrote its history after beta.11. The accepted beta.11 commit `33a0176903038237a64a0cdd98f0680e2b6ea3d4` and upstream's rewritten commit `13bd83331ce22f10bc50a2cdab434ec9b724b6f7` have tree `79b2722a46945be3076d91e72ed9669710f60f7b`. The upgrade applies the release delta against that common tree on top of the protected Dinext branch.

- The Frappe 15 profile keeps RedisVL and the Qdrant vector store optional. They can be installed on compatible benches through the `redis-knowledge` and `qdrant-knowledge` extras.
- The voice embed keeps the host's session actions and includes upstream's authenticated socket and playback changes. SpeechKit dictation, optional custom provider headers, and bounded speech calls share the existing provider configuration.
- The fork keeps the Raven conversation access hook and carries run deadlines through retries, queued runs, and nested execution.
- The npm lockfile builds the SPA, Flow Builder, realtime voice and DeskAI. The acceptance workflow verifies the browser build alongside Raven integration tests.

Back up the site and run `bench --site <site> migrate`, then build the assets and clear the site cache. The [beta.12 migration notes](https://github.com/tridz-dev/huf/releases/tag/v1.0.0-beta.12) describe data and default role changes that also apply to a beta.11 to beta.13 update.
