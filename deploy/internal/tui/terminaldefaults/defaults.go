// Package terminaldefaults keeps Bubble Tea v1's package initializer from
// probing the terminal background on startup. Those probes otherwise put
// terminal escape sequences in machine-readable output and can stall SSH.
package terminaldefaults

import "github.com/charmbracelet/lipgloss"

func init() { lipgloss.SetHasDarkBackground(true) }
