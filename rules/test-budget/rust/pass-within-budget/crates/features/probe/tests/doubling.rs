#![cfg(test)]
#[test]
fn doubles_and_stops_at_the_largest_number() {
    assert_eq!(probe::double(2), 4);
    assert_eq!(probe::double(u32::MAX), u32::MAX);
}
