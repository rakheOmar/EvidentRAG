# Rune OpenCode theme: design tokens

Research snapshot: Rune `dev` at commit [`fac59e4dfc5b178cf142e6f5a597d691e5697a02`](https://github.com/anomalyco/rune/tree/fac59e4dfc5b178cf142e6f5a597d691e5697a02/themes/opencode). This is the **Rune adaptation**, not a claim that every OpenCode product or web component has these exact dimensions. All source links below are pinned to this snapshot.

## Provenance and interpretation

[`assets/theme.json`][json] contains browser-resolved light and dark colors, shadow strings, and numeric custom properties. The [generator][generator] loads the `ui-button--playground` Storybook story from an external OpenCode checkout, collects stylesheet/root custom properties, resolves colors to `#RRGGBBAA` and shadows through Chromium, and converts numeric `rem` values using 16 px. The snapshot does not identify the OpenCode checkout revision. It combines light and dark numbers into one map, preferring light values on collisions. Consequently it is a useful captured output, not proof of all component-local values or of the latest OpenCode web UI.

[`lib.rs`][theme] maps both v2 and older color roles into Rune's `Kit`; `page` specifically uses older `background-base`, while `bg_base` uses v2. These are not interchangeable. The JSON includes legacy, v2, palette, syntax and markdown tokens; tables below are selected semantic values, not the complete palette. Values are authored sRGB `#RRGGBBAA`, including alpha, not pre-flattened colors. The theme sets `blend.mode = srgb` over v2 base; Rune retains authored alpha in sRGB but re-solves translucent colors for linear-light blending over that base. Some contrast overlays intentionally retain raw alpha for their actual surface. [Sources: theme data][json], [mapping and blend behavior][theme], [palette contract][kit].

## Selected colors

| Kit role / JSON token | Light | Dark |
|---|---|---|
| page / `background-base` | `#f8f8f8ff` | `#121212ff` |
| base / `v2-background-bg-base` | `#ffffffff` | `#161616ff` |
| deep / `v2-background-bg-deep` | `#fafafaff` | `#080808ff` |
| layers 01 / 02 | `#fafafaff` / `#f2f2f2ff` | `#242424ff` / `#2e2e2eff` |
| layers 03 / 04 | `#eeeeeeff` / `#dbdbdbff` | `#3a3a3aff` / `#5c5c5cff` |
| accent background | `#3b5cf6ff` | `#3b5cf6ff` |
| base / muted / faint text | `#161616ff` / `#5c5c5cff` / `#808080ff` | `#fafafaff` / `#aeaeaeff` / `#808080ff` |
| base border | `#0000001a` | `#ffffff1a` |
| focus border | `#7698fdff` | `#a2bcffff` |
| hover overlay | `#0000000a` | `#ffffff0f` |
| danger / success foreground | `#b82d35ff` / `#198b43ff` | `#f17471ff` / `#6bd586ff` |

Except the named page token, these are respectively `v2-background-bg-*`, `v2-text-text-*`, `v2-border-border-*`, `v2-overlay-simple-overlay-hover`, and `v2-state-fg-*` from the [snapshot][json], as mapped by the [theme][theme]. The theme's separate brand helper is ember step 9, `#fc533aff` in both modes; it is **not** the interactive blue accent. The file supplies many 12-step color scales and separate status backgrounds/borders. [Source][theme].

## Radius, type, and spacing

* **Explicit Rune theme overrides:** `xs/sm/md/lg/xl` radii are **2/4/6/8/10** points. The captured numeric custom properties have the same `radius-*` numbers. [Sources: theme][theme], [data][json].
* **Fonts:** bundled Inter Variable for sans and IBM Plex Mono regular and medium for mono; family names are `Inter` and `IBM Plex Mono`. Supplying the font bytes and families to the app is separate from selecting `kit()`. [Source][theme].
* **Explicit Rune type styles**, in points as size / line height / weight / tracking: UI `13/20/440/-0.04`, UI medium `13/20/530/-0.04`, compact `13/16/440/-0.04`; small `11/12/440/0.05`, small medium `11/12/530/0.05`; body `14/21/400/0` and medium weight 500; older small `13/19.5/400/0` and medium 500; older extra-small `12/18/400/0` and medium 500; mono `12/18/400`. Caption derives from small at 16 line height. [Sources: theme][theme], [type contract][kit].
* **Captured web numeric properties**, not necessarily every component's applied style: base spacing **4 px**; font sizes small/base/large/x-large **13/14/16/20 px**; regular/medium/bold weights **400/500/670**; base/compact/tight line heights **20/16/12 px**; tracking normal/tight/tightest **0/-0.16/-0.32 px**. Breakpoints sm/md/lg/xl/2xl are **640/768/1024/1280/1536 px**; session container is **744 px**. These snapshot values are distinct from the explicit Rune type styles above. [Source][json].

## Component defaults versus overrides

The OpenCode theme sets `metrics: Metrics::default()`, so it does **not** override Rune's component sizing/padding table. Default metric entries are `None`, which makes each component use its own built-in metric, often with the theme's radius and type. Examples below are Rune defaults **as used with this theme**, not verified web OpenCode component tokens. [Sources: theme][theme], [metrics][metrics].

| Component | Built-in dimensions, points |
|---|---|
| Push button mini/small/regular/large/extra-large | heights **16/20/24/28/36**; horizontal padding **8/10/12/14/18**; radii use themed sm/sm/md/lg/xl = **4/4/6/8/10** |
| Icon button same sizes | square **16/20/24/28/36**; icon **12/16/16/16/18**; radii **4/4/6/6/8** |
| Text field | height **28**, large **32**, horizontal padding **8**, radius **6**, focus outline **1** inset by **1** |
| Segmented control | height **28**, horizontal padding **12**, radius **6**, inset/gap **0** |
| Standard switch | track **28 × 16**, thumb **14**, inset **1** |

These are only examples; sizes may vary by component appearance, explicit caller options, and deprecated sizing APIs. `Metrics` also has defaults for overlays and other controls; see [metrics][metrics] and [overlay metrics][overlays]. There is no basis here to infer a universal spacing scale for every rendered layout.

## Elevation and motion

The theme loads the captured mode-specific `v2-elevation-*` shadows for raised, floating, overlay, buttons, input, elements and switches, plus older `shadow-md`; it adds a separately specified knob shadow. For example, light floating has a **0.5 px** black-alpha ring followed by drops at **0 4 8** and **0 8 16 px**, while dark floating has a light top line and ring followed by dark drops. The precise RGBA layers and order are in the [data][json] and [mapping/tests][theme].

Rune explicitly substitutes critically damped springs `control: (0.2, 0)`, `overlay: (0.24, 0)`, and `disclosure: (0.3, 0)`; other motion fields inherit `Motion::default()`. The source describes these as approximations of the web's 85–170 ms ease-outs, **not identical timing curves**. [Source][theme].

## Limits

The capture covers one Storybook story and readable stylesheets/root properties; the generator silently skips inaccessible stylesheets, nonnumeric expressions and values it cannot classify. It is not a full inventory of local CSS declarations, responsive behavior, accessibility/contrast conformance, runtime app customization, or exact rendered pixels. `rem` conversion assumes 16 px; alpha and compositing depend on the surface and blend mode. No visual or live browser verification was performed. Use the pinned sources and test the actual target rather than treating this note as a complete design-system specification. [Sources: generator][generator], [theme][theme].

[json]: https://github.com/anomalyco/rune/blob/fac59e4dfc5b178cf142e6f5a597d691e5697a02/themes/opencode/assets/theme.json
[theme]: https://github.com/anomalyco/rune/blob/fac59e4dfc5b178cf142e6f5a597d691e5697a02/themes/opencode/src/lib.rs
[generator]: https://github.com/anomalyco/rune/blob/fac59e4dfc5b178cf142e6f5a597d691e5697a02/themes/opencode/tools/theme.mjs
[kit]: https://github.com/anomalyco/rune/blob/fac59e4dfc5b178cf142e6f5a597d691e5697a02/crates/rune-kit/src/tokens/kit.rs
[metrics]: https://github.com/anomalyco/rune/blob/fac59e4dfc5b178cf142e6f5a597d691e5697a02/crates/rune-kit/src/tokens/metrics.rs
[overlays]: https://github.com/anomalyco/rune/blob/fac59e4dfc5b178cf142e6f5a597d691e5697a02/crates/rune-kit/src/tokens/metrics/overlays.rs
