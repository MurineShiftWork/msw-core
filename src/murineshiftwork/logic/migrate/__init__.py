"""v2 to schema 3 config migration and the equivalence report.

Two inputs that the config repo keeps drive everything here, so the package holds no
facts about any site:

- the **migration map**: what the v2 files do not say (which setups share a machine,
  machine, device and box names, task role maps, procedure presets, exclusions, the
  differences the report accepts);
- the **alias table**: every flat v2 task-settings key with its schema 3 path, its
  status (``moved``, ``renamed``, ``derived-at-bind``, ``dropped``), its unit
  conversion and, for derived keys, the bind rule that rebuilds the v2 value.

:mod:`.tree` writes the schema 3 tree from a v2 tree; :mod:`.equivalence` resolves the
written tree for every combination of a v2 baseline and compares the two through the
alias table read backwards (:mod:`.view`).
"""
