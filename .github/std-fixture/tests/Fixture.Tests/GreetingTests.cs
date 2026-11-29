using Fixture;
using Xunit;

namespace Fixture.Tests;

public sealed class GreetingTests
{
    [Fact]
    public void GreetsByName() => Assert.Equal("Hello, Ada", Greeting.For("Ada"));

    [Fact]
    public void GreetsWithoutAName() => Assert.Equal("Hello", Greeting.For(" "));
}
