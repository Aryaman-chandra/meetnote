//go:build !darwin

package detector

func readMacOSMediaSnapshot() MacOSMediaSnapshot { return MacOSMediaSnapshot{} }
