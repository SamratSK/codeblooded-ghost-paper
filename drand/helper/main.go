// tlockhelper locks bytes to a future drand round, on local nodes or public Quicknet.
//
//	tlockhelper info   -node 127.0.0.1:8201
//	tlockhelper lock   -node ... -chain HASH -time UNIX  < secret  > locked
//	tlockhelper unlock -node ... -chain HASH             < locked  > secret
//	tlockhelper lock   -node https://api.drand.sh -chain QUICKNET_HASH -time UNIX
//
// Exit code 3 means "too early".
package main

import (
	"bytes"
	"context"
	"encoding/hex"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"os"
	"strings"
	"time"

	"github.com/drand/drand/v2/crypto"
	pb "github.com/drand/drand/v2/protobuf/drand"
	"github.com/drand/kyber"
	"github.com/drand/tlock"
	drandhttp "github.com/drand/tlock/networks/http"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials/insecure"
)

const quicknetHash = "52db9ba70e0cc0f6eaf7803dd07447a1f5477735fd3f661792ba94600c84e971"
const quicknetPeriod = 3

type network struct {
	client pb.PublicClient
	info   *pb.ChainInfoPacket
	scheme crypto.Scheme
	key    kyber.Point
}

func (n *network) ChainHash() string      { return hex.EncodeToString(n.info.Hash) }
func (n *network) PublicKey() kyber.Point { return n.key }
func (n *network) Scheme() crypto.Scheme  { return n.scheme }

// Current is the latest round that has started at time t (round 1 starts at genesis).
func (n *network) Current(t time.Time) uint64 {
	if t.Unix() < n.info.GenesisTime {
		return 1
	}
	return uint64((t.Unix()-n.info.GenesisTime)/int64(n.info.Period)) + 1
}

func (n *network) Signature(round uint64) ([]byte, error) {
	if round > n.Current(time.Now()) {
		return nil, tlock.ErrTooEarly
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	beacon, err := n.client.PublicRand(ctx, &pb.PublicRandRequest{Round: round, Metadata: &pb.Metadata{BeaconID: "default"}})
	if err != nil {
		return nil, err
	}
	return beacon.Signature, nil
}

func (n *network) SwitchChainHash(hash string) error {
	if hash != n.ChainHash() {
		return errors.New("locked for a different drand network")
	}
	return nil
}

func connect(address, chain string) (*network, error) {
	conn, err := grpc.NewClient(address, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		return nil, err
	}
	client := pb.NewPublicClient(conn)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	info, err := client.ChainInfo(ctx, &pb.ChainInfoRequest{Metadata: &pb.Metadata{BeaconID: "default"}})
	if err != nil {
		return nil, err
	}
	scheme, err := crypto.SchemeFromName(info.SchemeID)
	if err != nil {
		return nil, err
	}
	key := scheme.KeyGroup.Point()
	if err := key.UnmarshalBinary(info.PublicKey); err != nil {
		return nil, err
	}
	n := &network{client: client, info: info, scheme: *scheme, key: key}
	if chain != "" && chain != n.ChainHash() {
		return nil, errors.New("this node serves a different chain than the pinned one")
	}
	return n, nil
}

func run() error {
	if len(os.Args) < 2 {
		return errors.New("usage: tlockhelper info|lock|unlock")
	}
	flags := flag.NewFlagSet(os.Args[1], flag.ExitOnError)
	node := flags.String("node", "127.0.0.1:8201", "local drand node address or Quicknet HTTPS relay")
	chain := flags.String("chain", "", "expected chain hash")
	when := flags.Int64("time", 0, "unix time to open at (lock)")
	flags.Parse(os.Args[2:])

	var beacon tlock.Network
	var period int64
	if strings.HasPrefix(*node, "https://") {
		if *chain != quicknetHash || os.Args[1] == "info" {
			return errors.New("HTTPS mode supports Quicknet lock and unlock only")
		}
		n, err := drandhttp.NewNetwork(*node, *chain)
		if err != nil {
			return err
		}
		beacon, period = n, quicknetPeriod
	} else {
		n, err := connect(*node, *chain)
		if err != nil {
			return err
		}
		if os.Args[1] == "info" {
			return json.NewEncoder(os.Stdout).Encode(map[string]any{
				"chain": n.ChainHash(), "scheme": n.info.SchemeID, "period": n.info.Period,
				"genesis": n.info.GenesisTime, "round": n.Current(time.Now()),
			})
		}
		beacon, period = n, int64(n.info.Period)
	}
	in, err := io.ReadAll(io.LimitReader(os.Stdin, 1<<20))
	if err != nil {
		return err
	}
	var out bytes.Buffer
	switch os.Args[1] {
	case "lock":
		if *chain == "" || *when <= 0 {
			return errors.New("lock needs -chain and -time")
		}
		// first round that starts at or after the requested time: never earlier
		round := beacon.Current(time.Unix(*when+period-1, 0))
		err = tlock.New(beacon).Strict().Encrypt(&out, bytes.NewReader(in), round)
	case "unlock":
		err = tlock.New(beacon).Strict().Decrypt(&out, bytes.NewReader(in))
	default:
		return errors.New("unknown command")
	}
	if err != nil {
		return err
	}
	_, err = os.Stdout.Write(out.Bytes())
	return err
}

func main() {
	if err := run(); err != nil {
		fmt.Fprintln(os.Stderr, err)
		if errors.Is(err, tlock.ErrTooEarly) || bytes.Contains([]byte(err.Error()), []byte("too early")) {
			os.Exit(3)
		}
		os.Exit(1)
	}
}
