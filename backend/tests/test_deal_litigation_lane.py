"""deal_litigation lane (Bruno, 2026-12-14): a signed deal fought in court is its own lane.

Run: python backend/tests/test_deal_litigation_lane.py
"""
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import _post_board as pb  # noqa: E402

CASES = [
    ("deal_litigation", "deal_litigation"),
    ("merger_arb - FTC sued to block, PI hearing pending", "deal_litigation"),
    ("Busted deal: specific performance suit in Delaware Chancery", "deal_litigation"),
    ("antitrust trial on the merger", "deal_litigation"),
    ("Delaware TRO bars termination", "deal_litigation"),
    # must NOT move
    ("merger_arb (antitrust)", "merger_arb"),
    ("complicated merger-arb, cross-border", "merger_arb"),
    ("take-private, go-shop", "merger_arb"),
    ("distressed / restructuring", "distressed"),
    ("distressed - mass-tort litigation overhang", "distressed"),
    ("spin-off", "spinoff"),
    ("fresh crash", "fresh_crash"),
    ("PDUFA binary", "bio_convergence"),
    ("FDA briefing doc", "briefing_doc"),
]


def main():
    bad = []
    for text, want in CASES:
        got = pb.canon_lane(text)
        if got != want:
            bad.append(f"{text!r}: got {got}, want {want}")
    assert "deal_litigation" in pb.LANE_PRIORITY, "deal_litigation missing from LANE_PRIORITY"
    assert pb.resolution_driver("deal_litigation", "FTC v. X") == "Deal_litigation"
    assert pb.SUPER.get("Deal_litigation") == "Deal-completion"
    assert pb.METHOD_FOR_LANE.get("deal_litigation") == "spread"
    import _basket13_inject as bi
    assert bi._DRIVER_LANE.get("Deal_litigation") == "deal_litigation"
    assert bi._super_cluster_of("Deal_litigation") == "Deal-completion"
    if bad:
        print("FAIL\n  " + "\n  ".join(bad))
        sys.exit(1)
    print(f"PASS: {len(CASES)} lane strings, driver, super-cluster, valuation method, Basket-13 maps")


if __name__ == "__main__":
    main()
