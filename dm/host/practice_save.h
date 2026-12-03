// Practice saves (practice_save.c): the game's save mount goes to a practice folder that holds one folder of a save pack, filled again at each start
#pragma once
#include <stddef.h>

// DM_PRACTICE_SAVE: the save pack's folder (a copy of a whole save) to practise from; NULL when unset or empty
const char *dm_practice_save_segment(void);
// the practice folder that stands in for the save folder save (DM_SAVE): <its parent>/practice/save; 0, or -1 when it does not fit in n
int dm_practice_save_dir(const char *save, char *out, size_t n);
// Fills dst again: segment's practice slot (the profile's saves.tsv), and each file of the whole save from player, the player's committed save, when it has it,
// else from segment. Only dst and dst.stage beside it are written. 0, or -1 with a red line and dst left empty
int dm_practice_save_stage(const char *segment, const char *player, const char *dst);
