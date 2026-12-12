# tools/ (vendored build helpers)

These are small helpers with no dependencies. The deck builder uses them, and they are vendored here so the repository can rebuild its deck on any machine.

| File | Used by | What it is |
| --- | --- | --- |
| `deckshell.py`, `deckshell.css`, `deckshell.js` | `deck/build_deck.py` | A deck shell that produces one HTML file: outline, keyboard and hash navigation, light and dark themes, print and phone layouts, and animated line sigils |
| `living-ui.css`, `living-ui.js` | the deck (inlined by `deckshell.py`) | The "living UI" motion layer: animated sigils, staggered entrances, growing bars and flowing paths. It respects reduced motion |

To rebuild the deck with the latest published results, run `python3 deck/build_deck.py`.
