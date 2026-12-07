export const score = (values: ReadonlyArray<number>): number => {
  let total = 0;
  if (values.length > 1) {
    total += 1;
  }
  if (values.length > 2) {
    total += 2;
  }
  if (values.length > 3) {
    total += 3;
  }
  if (values.length > 4) {
    total += 4;
  }
  if (values.length > 5) {
    total += 5;
  }
  if (values.length > 6) {
    total += 6;
  }
  if (values.length > 7) {
    total += 7;
  }
  if (values.length > 8) {
    total += 8;
  }
  if (values.length > 9) {
    total += 9;
  }
  if (values.length > 10) {
    total += 10;
  }
  if (values.length > 11) {
    total += 11;
  }
  if (values.length > 12) {
    total += 12;
  }
  return total;
};
