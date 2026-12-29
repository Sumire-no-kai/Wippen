# Wippen brand guide

This is the single source of truth for Wippen's visual design. The website, the command-line interface, the README, the documentation and social media images all follow it. Any change must be made here first and recorded in the decision record in [docs/plan.md](../plan.md).

## Logo

The logo is a **W made of five piano keys**. The middle key is pressed and is Brass.

| File | Where to use it |
|---|---|
| [`wippen-mark-dark.svg`](wippen-mark-dark.svg) | Dark backgrounds: Ivory keys, Brass #E0A93B |
| [`wippen-mark-light.svg`](wippen-mark-light.svg) | Light backgrounds: Ebony keys, Dark brass #A8741A |
| [`wippen-icon.svg`](wippen-icon.svg) | App icon, social media avatar: the dark version on an Ebony square, with 2 cells of margin on every side |

Background: the wippen is a lever in the piano action that passes the motion of the key to the hammer. The pressed middle key stands for "an action being executed".

Usage:

- It is drawn on a 16 × 16 pixel grid and **must be scaled only by whole multiples**: 16, 32, 64, 128, 256 px. Other scale factors blur it.
- Do not add gradients, shadows, outlines or rounded corners. Leave the icon's rounded corners to the operating system.
- Do not change the length or spacing of the keys. The middle key always uses the accent colour, and the other four always use the text colour.
- Leave at least 2 cells of clear space around it (at the current scale).

Wordmark: `wippen`, all lowercase, set in Silkscreen. When the pronunciation needs a hint, the two p's may use the accent colour.

One-sentence description: A terminal coding agent you can replay and evaluate, step by step.

Pronunciation: WIP-en. When introducing it out loud, add "two p's".

## Colours

The colours come from the piano: Ebony and Ivory are the keys, Brass is the metal hardware inside the piano, and Felt red is the felt on the hammers.

| Name | Value | Use | CLI equivalent |
|---|---|---|---|
| Ebony | `#121110` | Dark background | Terminal default background |
| Ivory | `#F3EEE2` | Text on dark backgrounds; light background | Terminal default foreground |
| Brass | `#E0A93B` | Accent: the cursor, things that need your attention or confirmation | ANSI yellow |
| Dark brass | `#A8741A` | Accent on light backgrounds | ANSI yellow |
| Grey | `#8A857B` | Secondary text, hints | ANSI bright black |
| Divider | `#2A2824` | Lines and borders on dark backgrounds | No colour; use characters |
| Green | `#6FB07F` | Success, for status only | ANSI green |
| Felt red | `#D2563E` | Failure, denial, for status only | ANSI red |

Rules:

- **The accent colour must appear in only one place on a screen.** Keep Brass for what really needs attention.
- Red and green mean only success and failure, never decoration. They also differ in lightness, so users with colour vision deficiency can tell them apart.
- The CLI must use only standard ANSI colours and never hard-code RGB, so it stays coherent when the user changes the terminal colour scheme.
- In the CLI, information the user needs to read (model, paths, numbers, tool results, command descriptions) uses the default foreground colour. Bright black is only for horizontal rules, key hints, placeholder text, separator dots, step numbers, the language name above a code block and the line of timings and tokens under a reply. Its actual colour depends on the user's terminal theme and is close to the background in many themes; the contrast ratios given here hold only on an Ebony background. Fixed grey backgrounds built into third-party components (such as the completion menu) must also be replaced with the terminal's default colour. `/usage` shows the last reply's timings in the default colour.
- In the CLI, what the user submitted is bold in the default foreground colour, so it stands apart from the reply below it. The recap of a resumed session does the same.
- In the CLI, headings and `**bold**` text in a reply are bold in the default foreground colour, without their marks. Fenced code is indented, and the name of its language above it is bright black. A reply gets no other styles and no colours of its own.
- Contrast (computed with the WCAG formula on 2026-11-29): on dark backgrounds, Ivory, Brass, Grey and Green all exceed the 4.5:1 required for body text. Felt red is about 4.6:1, just above the threshold, so Felt red text must not be made any darker. On light backgrounds, Dark brass is about 3.5:1, which suits only graphics and large text, not small body text.

## Fonts

| Font | Where to use it |
|---|---|
| [Silkscreen](https://fonts.google.com/specimen/Silkscreen) | Pixel font: the logo wordmark, large headings, the splash screen. Not for body text |
| [JetBrains Mono](https://fonts.google.com/specimen/JetBrains+Mono) | Monospace font: body text and code; on the website, commands, code, terminal and log excerpts |
| [Geist](https://fonts.google.com/specimen/Geist) | Website only: headings and body text. See [Website](#website) |
| System font | CJK text |

Both fonts are available free on Google Fonts.

## Command line

Symbols:

| Symbol | Colour | Meaning |
|---|---|---|
| `●` | Default foreground | Tool call |
| `✓` | Green | Done |
| `✗` | Red | Failed or denied |
| `?` | Yellow | Waiting for your confirmation |
| `▌` | Yellow | Input cursor |
| `↺` | Bright black | Can replay from this step |

Splash screen: the logo is built from block characters only, with the middle key in ANSI yellow. It displays in any terminal and needs no image:

```text
██ ██ ██ ██ ██
██ ██ ██ ██ ██
   ██ ██ ██
   ██    ██
   ██    ██
```

(The third column, which is the middle key, uses ANSI yellow.)

## Website

The official website at <https://wippen.sumirenokai.com> uses design C1, chosen on 2026-12-08 from the homepage directions compared on a design canvas. Its source is in the private repository `Sumire-no-kai/Wippen_Official-Website`. It follows this guide with the additions below.

- **Type.** Geist sets headings and body text. JetBrains Mono sets commands, code, terminal and log excerpts. Silkscreen sets the wordmark and short section labels.
- **Colours.** The site adds these tones to the palette. Contrast was computed with the WCAG formula on 2026-12-06.

| Name | Value | Use |
|---|---|---|
| Ebony raised | `#1A1917` | Raised surfaces on dark backgrounds, such as the command box and the terminal window |
| Ivory soft | `#B5AFA3` | Secondary text on dark backgrounds, 8.7:1 on Ebony |
| Ivory sunken | `#EAE4D6` | Cards on light backgrounds |
| Ink grey | `#5E5A52` | Secondary text on Ivory, 5.9:1. Grey is only 3.2:1 there, so it is not used for text on light backgrounds |
| Rule | `#D6CFBF` | Lines and borders on Ivory |
| Rule strong | `#C9C1AF` | Borders on Ivory sunken |

- **Shapes.** The logo stays square. Interface elements on the site have rounded corners: 8 to 10 px for buttons and inputs, 14 to 16 px for cards and windows, and full rounding for pills.
- **Accent.** The one-place rule applies to each screen of the site. The logo's middle key does not count.
- **Motion.** Motion shows what Wippen does: a session that plays itself, a command typing out, the home page headline typing out character by character behind an Ivory caret that blinks once it is done, numbers counting up to their measured values. The headline's caret is Ivory, not Brass, because the session on the same screen holds the accent. The logo's key press moves by whole cells. With reduced motion, every element shows its final state at once.
- **Content.** Terminal pictures copy the CLI's real strings and are labelled as illustrations. Every number shows its sample size, model, date and a link to its record.

## Origin

This design was chosen on 2026-11-29 after comparing six pixel-art directions on a design canvas: the piano action, the prompt, the piano-key W, a seesaw, a single key, and a w with a pivot. The piano-key W was chosen. The canvas is a private link; this file is the source of truth.
