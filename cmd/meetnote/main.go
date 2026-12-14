package main

import (
	"os"

	"github.com/Aryaman-chandra/meetnote/internal/cli"
)

func main() {
	os.Exit(cli.Run(os.Args[1:]))
}
