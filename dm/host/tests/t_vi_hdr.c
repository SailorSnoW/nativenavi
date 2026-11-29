// nn::vi's HDR status and paper white (hle_vi.c) from the present's answer (nvn_present.inc mtl_hdr_vi), as the SDK's DefaultDisplay::QueryHdrStatus fills them:
// the flag is format == 1, the peak a u16 in nits
#include "../../gfx/hle_vi.c"

static int checks, failed;
#define CHECK(c, msg) do { checks++; if (!(c)) { failed++; fprintf(stderr, "FAIL: %s\n", msg); } } while (0)
static int g_hdr_on, g_hdr_req;
static uint16_t g_hdr_peak;
int mtl_hdr_vi(uint16_t *peak) { *peak = g_hdr_on ? g_hdr_peak : 0; return g_hdr_on; }
int mtl_hdr_requested(void) { return g_hdr_req; }
uint64_t now_ns(void) { return 0; }
uint64_t dm_nvn_frame_count(void) { return 0; }
int dm_guest_as_contains(uintptr_t address) { (void)address; return 0; }   // hle_bigstack.c: no guest address space

int main(void) {
    uint8_t on = 9;
    uint32_t fmt = 9;
    uint16_t peak = 9, white = 0;
    CHECK(h_vi_HdrStatus(&on, &fmt, &peak, NULL) == RES_OK && on == 0 && fmt == 0 && peak == 0, "SDR by default: off, format 0, peak 0");
    g_hdr_req = 2; g_hdr_on = 1; g_hdr_peak = 3120;
    CHECK(h_vi_HdrStatus(&on, &fmt, &peak, NULL) == RES_OK && on == 1 && fmt == 1 && peak == 3120, "Game's HDR on an EDR screen: on, format 1, the screen's peak");
    CHECK(h_vi_HdrStatus(NULL, NULL, NULL, NULL) == RES_OK, "null outputs are skipped");
    g_hdr_on = 0;
    CHECK(h_vi_HdrStatus(&on, &fmt, &peak, NULL) == RES_OK && on == 0 && fmt == 0 && peak == 0, "Game's HDR on a screen without EDR headroom: SDR");
    CHECK(h_vi_PaperWhite(&white, NULL) == RES_OK && white == 203, "paper white 203 nits");
    CHECK(h_vi_HdrExtLum(NULL, 0, 710) == RES_OK && h_vi_HdrStdLum(NULL, 0, 203) == RES_OK && h_vi_HdrGamut(NULL, 0) == RES_OK && h_vi_HdrToneMap(NULL, 0) == RES_OK,
          "the layer HDR metadata is taken (logged with DM_HDR set)");
    printf("vi HDR status: %d checks, %d failed\n", checks, failed);
    return failed != 0;
}
