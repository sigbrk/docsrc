# Third-party notices

The original neutral SVG icon and conservative DOM text extractor are part of this implementation.

The `docsrc` wordmark uses IBM Plex Mono Bold, distributed under the SIL Open Font License 1.1. The font and its license are bundled with the extension.

Development compiler: TypeScript 5.8.3 (Microsoft, Apache-2.0), exact package pin and registry integrity in `package-lock.json`; not bundled into `dist/`. https://github.com/microsoft/TypeScript/blob/v5.8.3/LICENSE.txt

Preferred future extractor: Defuddle (MIT), https://github.com/kepano/defuddle, subject to exact package pin, code audit, `useAsync:false`, network instrumentation and fixture qualification. Mozilla Readability 0.6.0 (Apache-2.0) is an alternative; https://github.com/mozilla/readability. Neither library was available in the offline runtime, and neither is claimed to be integrated. No Obsidian source or trademark assets were copied. Before incorporating a third-party library, preserve its exact notices and license.

Optional development tools: Mozilla web-ext (install/qualification not run), Python Playwright and Chromium for the separate offline DOM tests (not shipped with the extension).
